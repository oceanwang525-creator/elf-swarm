/*
 * elf_worker.cpp (v2.0) - Cross-Platform Zero-Dependency LAN Worker
 * Builds native standalone binaries for:
 *   - Windows x64           (ElfSwarmWorker.exe)
 *   - macOS Apple Silicon   (ElfSwarmWorker-mac-arm64)
 *   - macOS Intel x86_64    (ElfSwarmWorker-mac-x64)
 *
 * Features:
 *   - Double-click friendly: auto-discovers LAN Host via UDP broadcast (port 18766),
 *     remembers Host IP in elf_worker.ini, or accepts --host <ip> --port <p> --threads <N>
 *   - Dynamic NVIDIA GPU probe on Windows (nvcuda.dll) & Apple Silicon chip detection on macOS
 *   - Lock-free multi-threaded C++20 v2.0 solver engine (5 strategies + lvl4 MITM + 49->48 BnB)
 *   - Heartbeat thread + graceful Ctrl+C / SIGTERM deregistration (immediate lease release)
 */

#ifdef _WIN32
  #define _WINSOCK_DEPRECATED_NO_WARNINGS
  #include <winsock2.h>
  #include <ws2tcpip.h>
  #include <windows.h>
  using sock_t = SOCKET;
  static constexpr sock_t BAD_SOCK = INVALID_SOCKET;
  static inline void close_sock(sock_t s) { closesocket(s); }
#else
  #include <arpa/inet.h>
  #include <csignal>
  #include <netdb.h>
  #include <netinet/in.h>
  #include <sys/socket.h>
  #include <sys/time.h>
  #include <unistd.h>
  #ifdef __APPLE__
    #include <sys/sysctl.h>
  #endif
  using sock_t = int;
  static constexpr sock_t BAD_SOCK = -1;
  static inline void close_sock(sock_t s) { close(s); }
#endif

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fstream>
#include <iostream>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include "elf_engine.hpp"
#include "mini_json.hpp"

static std::atomic<bool> g_stop{false};
static std::mutex g_log_mtx;

#ifdef _WIN32
static BOOL WINAPI console_ctrl_handler(DWORD ctrl_type) {
    if (ctrl_type == CTRL_C_EVENT || ctrl_type == CTRL_BREAK_EVENT || ctrl_type == CTRL_CLOSE_EVENT) {
        g_stop.store(true);
        return TRUE;
    }
    return FALSE;
}
#else
static void posix_sig_handler(int) {
    g_stop.store(true);
}
#endif

static inline void sleep_ms(int ms) {
    std::this_thread::sleep_for(std::chrono::milliseconds(ms));
}

static void set_sock_timeout(sock_t s, int opt, int timeout_ms) {
#ifdef _WIN32
    DWORD tv = (DWORD)timeout_ms;
    setsockopt(s, SOL_SOCKET, opt, (const char*)&tv, sizeof(tv));
#else
    struct timeval tv{};
    tv.tv_sec = timeout_ms / 1000;
    tv.tv_usec = (timeout_ms % 1000) * 1000;
    setsockopt(s, SOL_SOCKET, opt, (const char*)&tv, sizeof(tv));
#endif
}

static void log_line(const std::string& msg) {
    std::lock_guard<std::mutex> lk(g_log_mtx);
    std::time_t t = std::time(nullptr);
    std::tm lt{};
#ifdef _WIN32
    localtime_s(&lt, &t);
#else
    localtime_r(&t, &lt);
#endif
    std::printf("[%02d:%02d:%02d] %s\n", lt.tm_hour, lt.tm_min, lt.tm_sec, msg.c_str());
    std::fflush(stdout);
}

struct HardwareInfo {
    std::string gpu_name = "None";
    int vram_mb = 0;
    std::string platform = "Unknown";
};

static HardwareInfo probe_hardware() {
    HardwareInfo info;
#ifdef _WIN32
    info.platform = "Windows-x64";
    HMODULE mod = LoadLibraryA("nvcuda.dll");
    if (!mod) return info;
    using cuInit_t = int(__stdcall*)(unsigned int);
    using cuDeviceGetCount_t = int(__stdcall*)(int*);
    using cuDeviceGet_t = int(__stdcall*)(int*, int);
    using cuDeviceGetName_t = int(__stdcall*)(char*, int, int);
    using cuDeviceTotalMem_t = int(__stdcall*)(size_t*, int);

    auto fInit = (cuInit_t)GetProcAddress(mod, "cuInit");
    auto fCount = (cuDeviceGetCount_t)GetProcAddress(mod, "cuDeviceGetCount");
    auto fGet = (cuDeviceGet_t)GetProcAddress(mod, "cuDeviceGet");
    auto fName = (cuDeviceGetName_t)GetProcAddress(mod, "cuDeviceGetName");
    auto fMem = (cuDeviceTotalMem_t)GetProcAddress(mod, "cuDeviceTotalMem_v2");
    if (!fMem) fMem = (cuDeviceTotalMem_t)GetProcAddress(mod, "cuDeviceTotalMem");

    if (fInit && fCount && fGet && fName && fInit(0) == 0) {
        int cnt = 0;
        if (fCount(&cnt) == 0 && cnt > 0) {
            int dev = 0;
            if (fGet(&dev, 0) == 0) {
                char buf[256] = {0};
                if (fName(buf, sizeof(buf) - 1, dev) == 0) info.gpu_name = buf;
                if (fMem) {
                    size_t bytes = 0;
                    if (fMem(&bytes, dev) == 0) info.vram_mb = (int)(bytes / (1024ULL * 1024ULL));
                }
            }
        }
    }
    FreeLibrary(mod);
#elif defined(__APPLE__)
  #if defined(__aarch64__) || defined(__arm64__)
    info.platform = "macOS-ARM64";
  #else
    info.platform = "macOS-x64";
  #endif
    char brand[256] = {0};
    size_t sz = sizeof(brand) - 1;
    if (sysctlbyname("machdep.cpu.brand_string", brand, &sz, nullptr, 0) == 0 && brand[0]) {
        info.gpu_name = std::string(brand);
    } else {
        info.gpu_name = info.platform;
    }
    uint64_t memsize = 0;
    size_t msz = sizeof(memsize);
    if (sysctlbyname("hw.memsize", &memsize, &msz, nullptr, 0) == 0) {
        info.vram_mb = (int)(memsize / (1024ULL * 1024ULL));
    }
#else
    info.platform = "Linux-x64";
#endif
    return info;
}

static std::string get_hostname_str() {
    char buf[256] = {0};
#ifdef _WIN32
    DWORD sz = sizeof(buf) - 1;
    if (GetComputerNameA(buf, &sz)) return std::string(buf);
    return "WindowsPC";
#else
    if (gethostname(buf, sizeof(buf) - 1) == 0 && buf[0]) return std::string(buf);
    return "MacNode";
#endif
}

struct DiscoveredHost {
    bool found = false;
    std::string ip;
    int port = 18765;
    int score = 0;
};

static DiscoveredHost discover_lan_host(int udp_port = 18766, int timeout_ms = 1200) {
    DiscoveredHost res;
    sock_t sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock == BAD_SOCK) return res;
    int bcast = 1;
    setsockopt(sock, SOL_SOCKET, SO_BROADCAST, (const char*)&bcast, sizeof(bcast));
    set_sock_timeout(sock, SO_RCVTIMEO, timeout_ms);

    sockaddr_in dst{};
    dst.sin_family = AF_INET;
    dst.sin_port = htons((uint16_t)udp_port);
    dst.sin_addr.s_addr = INADDR_BROADCAST;

    const char* ping = "ELF_SWARM_DISCOVER";
    sendto(sock, ping, (int)std::strlen(ping), 0, (sockaddr*)&dst, sizeof(dst));

    char buf[1024] = {0};
    sockaddr_in src{};
    socklen_t srclen = sizeof(src);
    int n = (int)recvfrom(sock, buf, sizeof(buf) - 1, 0, (sockaddr*)&src, &srclen);
    if (n > 0) {
        buf[n] = '\0';
        mjson::Value j;
        if (mjson::parse(buf, j) && j.type == mjson::Value::OBJ) {
            res.found = true;
            char ipbuf[64] = {0};
            inet_ntop(AF_INET, &src.sin_addr, ipbuf, sizeof(ipbuf));
            res.ip = j.at("host").as_str(ipbuf);
            res.port = (int)j.at("port").as_i64(18765);
            res.score = (int)j.at("score").as_i64(0);
        }
    }
    close_sock(sock);
    return res;
}

struct HttpResponse {
    int status = 0;
    std::string body;
    std::string error;
};

static HttpResponse http_request(const std::string& host, int port,
                                 const std::string& method, const std::string& path,
                                 const std::string& req_body, int timeout_ms = 15000) {
    HttpResponse resp;
    addrinfo hints{}, *ai = nullptr;
    hints.ai_family = AF_INET;
    hints.ai_socktype = SOCK_STREAM;
    std::string port_s = std::to_string(port);
    if (getaddrinfo(host.c_str(), port_s.c_str(), &hints, &ai) != 0 || !ai) {
        resp.error = "DNS/IP resolve failed for " + host;
        return resp;
    }

    sock_t s = socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
    if (s == BAD_SOCK) {
        freeaddrinfo(ai);
        resp.error = "socket() failed";
        return resp;
    }
    set_sock_timeout(s, SO_RCVTIMEO, timeout_ms);
    set_sock_timeout(s, SO_SNDTIMEO, timeout_ms);

    if (connect(s, ai->ai_addr, (int)ai->ai_addrlen) != 0) {
        close_sock(s);
        freeaddrinfo(ai);
        resp.error = "connect failed to " + host + ":" + port_s;
        return resp;
    }
    freeaddrinfo(ai);

    std::ostringstream req;
    req << method << " " << path << " HTTP/1.1\r\n"
        << "Host: " << host << ":" << port << "\r\n"
        << "Content-Type: application/json\r\n"
        << "Content-Length: " << req_body.size() << "\r\n"
        << "Connection: close\r\n\r\n"
        << req_body;
    std::string raw_req = req.str();

    size_t sent = 0;
    while (sent < raw_req.size()) {
        int n = (int)send(s, raw_req.data() + sent, (int)(raw_req.size() - sent), 0);
        if (n <= 0) {
            close_sock(s);
            resp.error = "send() failed";
            return resp;
        }
        sent += (size_t)n;
    }

    std::string raw_resp;
    char buf[8192];
    while (true) {
        int n = (int)recv(s, buf, sizeof(buf), 0);
        if (n > 0) raw_resp.append(buf, (size_t)n);
        else break;
    }
    close_sock(s);

    size_t hdr_end = raw_resp.find("\r\n\r\n");
    if (hdr_end == std::string::npos) {
        resp.error = "malformed HTTP response";
        return resp;
    }
    std::string hdr = raw_resp.substr(0, hdr_end);
    std::string body = raw_resp.substr(hdr_end + 4);
    size_t sp1 = hdr.find(' ');
    if (sp1 != std::string::npos) {
        resp.status = std::atoi(hdr.c_str() + sp1 + 1);
    }

    if (hdr.find("Transfer-Encoding: chunked") != std::string::npos ||
        hdr.find("transfer-encoding: chunked") != std::string::npos) {
        std::string decoded;
        size_t p = 0;
        while (p < body.size()) {
            size_t crlf = body.find("\r\n", p);
            if (crlf == std::string::npos) break;
            size_t chunk_len = (size_t)std::strtoull(body.substr(p, crlf - p).c_str(), nullptr, 16);
            p = crlf + 2;
            if (chunk_len == 0 || p + chunk_len > body.size()) break;
            decoded.append(body.data() + p, chunk_len);
            p += chunk_len + 2;
        }
        resp.body = std::move(decoded);
    } else {
        resp.body = std::move(body);
    }
    return resp;
}

static bool parse_program_json(const mjson::Value& arr, std::vector<elf::Instr>& out) {
    if (arr.type != mjson::Value::ARR) return false;
    out.clear();
    out.reserve(arr.arr.size());
    for (const auto& row : arr.arr) {
        if (row.type != mjson::Value::ARR || row.arr.size() != 4) return false;
        std::string ops = row.arr[0].as_str();
        uint8_t op = 0;
        if (ops == "+") op = elf::OP_ADD;
        else if (ops == "-") op = elf::OP_SUB;
        else if (ops == "*") op = elf::OP_MUL;
        else if (ops == "/") op = elf::OP_DIV;
        else return false;
        out.push_back({
            op,
            (uint8_t)row.arr[1].as_u64(),
            (uint8_t)row.arr[2].as_u64(),
            (uint8_t)row.arr[3].as_u64()
        });
    }
    return true;
}

static mjson::Value dump_program_json(const std::vector<elf::Instr>& prog) {
    static const char* OP_STR[4] = {"+", "-", "*", "/"};
    mjson::Value arr = mjson::Value::make_arr();
    arr.arr.reserve(prog.size());
    for (const auto& ins : prog) {
        mjson::Value row = mjson::Value::make_arr();
        row.arr.push_back(mjson::Value::make_str(OP_STR[ins.op & 3]));
        row.arr.push_back(mjson::Value::make_uint(ins.i));
        row.arr.push_back(mjson::Value::make_uint(ins.j));
        row.arr.push_back(mjson::Value::make_uint(ins.d));
        arr.arr.push_back(std::move(row));
    }
    return arr;
}

static std::string load_saved_host() {
    std::ifstream f("elf_worker.ini");
    std::string line;
    while (std::getline(f, line)) {
        if (line.rfind("host=", 0) == 0) return line.substr(5);
    }
    return "";
}

static void save_host_ini(const std::string& host, int port, int threads) {
    std::ofstream f("elf_worker.ini");
    if (f) {
        f << "host=" << host << "\nport=" << port << "\nthreads=" << threads << "\n";
    }
}

int main(int argc, char** argv) {
#ifdef _WIN32
    SetConsoleOutputCP(65001);
    SetConsoleCP(65001);
    SetConsoleCtrlHandler(console_ctrl_handler, TRUE);
    WSADATA wsa{};
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        std::cerr << "WSAStartup failed!\n";
        return 1;
    }
#else
    std::signal(SIGINT, posix_sig_handler);
    std::signal(SIGTERM, posix_sig_handler);
    std::signal(SIGPIPE, SIG_IGN);
#endif

    int hw_threads = (int)std::thread::hardware_concurrency();
    if (hw_threads <= 0) hw_threads = 4;
    int default_threads = std::max(1, hw_threads - 2);
    HardwareInfo hw = probe_hardware();
    std::string worker_name = get_hostname_str();

    std::string host;
    int port = 18765;
    int threads = 0;
    int max_tasks = 0;
    std::string bench_file;

    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        if (a == "--host" && i + 1 < argc) host = argv[++i];
        else if (a == "--port" && i + 1 < argc) port = std::atoi(argv[++i]);
        else if (a == "--threads" && i + 1 < argc) threads = std::atoi(argv[++i]);
        else if (a == "--name" && i + 1 < argc) worker_name = argv[++i];
        else if (a == "--max-tasks" && i + 1 < argc) max_tasks = std::atoi(argv[++i]);
        else if (a == "--bench" && i + 1 < argc) bench_file = argv[++i];
    }

    if (!bench_file.empty()) {
        std::ifstream f(bench_file);
        std::stringstream ss;
        ss << f.rdbuf();
        mjson::Value j;
        if (!mjson::parse(ss.str(), j)) {
            std::cerr << "Failed to parse bench JSON: " << bench_file << "\n";
#ifdef _WIN32
            WSACleanup();
#endif
            return 1;
        }
        elf::Puzzle pz;
        pz.id = j.at("puzzle_id").as_str("bench");
        pz.registers = (int)j.at("registers").as_i64(48);
        pz.limit = j.at("limit").as_u64(1000000000000000000ULL);
        for (const auto& x : j.at("start").arr) pz.start.push_back(x.as_u64());
        for (const auto& x : j.at("targets").arr) pz.targets.push_back(x.as_u64());
        std::vector<elf::Instr> prog;
        if (!parse_program_json(j.at("program"), prog)) {
            std::cerr << "Bad start program in bench JSON\n";
#ifdef _WIN32
            WSACleanup();
#endif
            return 1;
        }
        elf::SolveParams sp;
        sp.strategy = j.at("strategy").as_str("mitm_lns");
        sp.seconds = j.at("seconds").as_double(5.0);
        sp.seed_start = j.at("seed").as_u64(42);
        sp.holdout_k = (int)j.at("holdout_k").as_i64(2);

        elf::ElfSolver solver;
        auto res = solver.solve(pz, prog, {}, sp, &g_stop);
        std::printf("BENCH id=%s strategy=%s start=%d best=%d improved=%d moves=%llu rate=%.0f/s sched_ok=%llu elites=%zu bnb=%llu sec=%.2f\n",
                    pz.id.c_str(), sp.strategy.c_str(), res.start_len, res.best_len, (int)res.improved,
                    (unsigned long long)res.moves_evaluated,
                    res.elapsed_sec > 0 ? res.moves_evaluated / res.elapsed_sec : 0.0,
                    (unsigned long long)res.schedules_ok, res.elites.size(),
                    (unsigned long long)res.bnb_rescues, res.elapsed_sec);
#ifdef _WIN32
        WSACleanup();
#endif
        return 0;
    }

    std::printf("================================================================\n");
    std::printf("   The Elf Calculator - LAN Swarm Native C++20 Worker v2.0\n");
    std::printf("================================================================\n");
    std::printf("  运行平台 : %s\n", hw.platform.c_str());
    std::printf("  本机名称 : %s\n", worker_name.c_str());
    std::printf("  CPU 线程 : %d 核心/逻辑处理器\n", hw_threads);
    std::printf("  硬件/GPU : %s", hw.gpu_name.c_str());
    if (hw.vram_mb > 0) std::printf(" (%d MB)", hw.vram_mb);
    std::printf("\n----------------------------------------------------------------\n");
    std::fflush(stdout);

    if (host.empty()) {
        std::printf("正在局域网内自动搜索 Host 主机 (UDP 18766)...\n");
        std::fflush(stdout);
        auto disc = discover_lan_host(18766, 1200);
        std::string saved = load_saved_host();
        std::string suggested = disc.found ? disc.ip : (!saved.empty() ? saved : "127.0.0.1");
        if (disc.found) {
            port = disc.port;
            std::printf("  ✓ 自动发现主机: %s:%d (当前集群最佳总分: %d 步)\n",
                        disc.ip.c_str(), disc.port, disc.score);
        }
        std::printf("\n请输入 Host 主机 IP 地址 [直接回车使用 %s]: ", suggested.c_str());
        std::fflush(stdout);
        std::string line;
        if (std::getline(std::cin, line)) {
            while (!line.empty() && (line.back() == '\r' || line.back() == '\n' || line.back() == ' ')) line.pop_back();
            size_t colon = line.find(':');
            if (colon != std::string::npos) {
                host = line.substr(0, colon);
                port = std::atoi(line.substr(colon + 1).c_str());
            } else if (!line.empty()) {
                host = line;
            } else {
                host = suggested;
            }
        } else {
            host = suggested;
        }
    }

    if (threads <= 0) {
        if (argc <= 1) {
            std::printf("请输入并发计算线程数 [直接回车使用推荐 %d 线程]: ", default_threads);
            std::fflush(stdout);
            std::string line;
            if (std::getline(std::cin, line) && !line.empty()) {
                threads = std::atoi(line.c_str());
            }
        }
        if (threads <= 0) threads = default_threads;
    }
    threads = std::max(1, std::min(threads, 128));
    save_host_ini(host, port, threads);

    std::string worker_id;
    log_line("正在连接主机 http://" + host + ":" + std::to_string(port) + " ...");
    while (!g_stop.load()) {
        mjson::Value reg = mjson::Value::make_obj();
        reg.obj["name"] = mjson::Value::make_str(worker_name);
        reg.obj["cpu_cores"] = mjson::Value::make_int(hw_threads);
        reg.obj["threads"] = mjson::Value::make_int(threads);
        reg.obj["gpu_name"] = mjson::Value::make_str(hw.gpu_name);
        reg.obj["gpu_vram_mb"] = mjson::Value::make_int(hw.vram_mb);
        reg.obj["version"] = mjson::Value::make_str("cpp20-v2.0-" + hw.platform);

        auto r = http_request(host, port, "POST", "/api/register", mjson::dump(reg), 10000);
        if (r.status == 200) {
            mjson::Value resp;
            if (mjson::parse(r.body, resp) && resp.has("worker_id")) {
                worker_id = resp.at("worker_id").as_str();
                int score = (int)resp.at("current_score").as_i64(0);
                log_line("连接成功! worker_id=" + worker_id + " | 集群当前最佳: " + std::to_string(score) +
                         " 步 | 启动 " + std::to_string(threads) + " 个并发求解线程 (按 Ctrl+C 安全退出)");
                break;
            }
        }
        log_line("等待主机响应 (" + (r.error.empty() ? ("HTTP " + std::to_string(r.status)) : r.error) + ")，3 秒后重试...");
        for (int s = 0; s < 30 && !g_stop.load(); ++s) sleep_ms(100);
    }

    if (g_stop.load() || worker_id.empty()) {
#ifdef _WIN32
        WSACleanup();
#endif
        return 0;
    }

    std::atomic<uint64_t> total_moves{0};
    std::atomic<int> completed_tasks{0};

    std::thread hb_thread([&]() {
        while (!g_stop.load()) {
            for (int i = 0; i < 150 && !g_stop.load(); ++i) sleep_ms(100);
            if (g_stop.load()) break;
            mjson::Value hb = mjson::Value::make_obj();
            hb.obj["worker_id"] = mjson::Value::make_str(worker_id);
            hb.obj["total_moves"] = mjson::Value::make_uint(total_moves.load());
            http_request(host, port, "POST", "/api/heartbeat", mjson::dump(hb), 8000);
        }
    });

    std::vector<std::thread> pool;
    pool.reserve((size_t)threads);
    for (int tid = 0; tid < threads; ++tid) {
        pool.emplace_back([&, tid]() {
            elf::ElfSolver solver;
            while (!g_stop.load()) {
                if (max_tasks > 0 && completed_tasks.load() >= max_tasks) {
                    g_stop.store(true);
                    break;
                }
                mjson::Value lreq = mjson::Value::make_obj();
                lreq.obj["worker_id"] = mjson::Value::make_str(worker_id);
                lreq.obj["slot"] = mjson::Value::make_int(tid);
                auto lr = http_request(host, port, "POST", "/api/lease", mjson::dump(lreq), 15000);
                if (lr.status != 200) {
                    for (int s = 0; s < 30 && !g_stop.load(); ++s) sleep_ms(100);
                    continue;
                }
                mjson::Value task;
                if (!mjson::parse(lr.body, task) || !task.at("ok").as_bool(false)) {
                    for (int s = 0; s < 20 && !g_stop.load(); ++s) sleep_ms(100);
                    continue;
                }

                std::string lease_id = task.at("lease_id").as_str();
                elf::Puzzle pz;
                pz.id = task.at("puzzle_id").as_str();
                pz.registers = (int)task.at("registers").as_i64(48);
                pz.limit = task.at("limit").as_u64(1000000000000000000ULL);
                for (const auto& x : task.at("start").arr) pz.start.push_back(x.as_u64());
                for (const auto& x : task.at("targets").arr) pz.targets.push_back(x.as_u64());

                std::vector<elf::Instr> base_prog;
                if (!parse_program_json(task.at("program"), base_prog)) {
                    log_line("[T" + std::to_string(tid) + "] 警告: 无法解析起始程序 " + pz.id);
                    sleep_ms(500);
                    continue;
                }
                std::vector<std::vector<elf::Instr>> elites;
                if (task.has("elites") && task.at("elites").type == mjson::Value::ARR) {
                    for (const auto& ep : task.at("elites").arr) {
                        std::vector<elf::Instr> eprog;
                        if (parse_program_json(ep, eprog)) elites.push_back(std::move(eprog));
                    }
                }

                elf::SolveParams sp;
                sp.strategy = task.at("strategy").as_str("mitm_lns");
                sp.seconds = task.at("seconds").as_double(20.0);
                sp.seed_start = task.at("seed_start").as_u64(1);
                sp.seed_count = (int)task.at("seed_count").as_i64(1);
                const auto& prm = task.at("params");
                if (prm.has("holdout_k")) sp.holdout_k = (int)prm.at("holdout_k").as_i64(2);
                if (prm.has("p_deep")) sp.p_deep = prm.at("p_deep").as_double(0.30);
                if (prm.has("p_deep4")) sp.p_deep4 = prm.at("p_deep4").as_double(0.04);
                if (prm.has("sa_temp")) sp.sa_temp = prm.at("sa_temp").as_double(0.65);
                if (prm.has("slack")) sp.slack = (int)prm.at("slack").as_i64(2);

                auto res = solver.solve(pz, base_prog, elites, sp, &g_stop);
                total_moves.fetch_add(res.moves_evaluated);
                int done_n = completed_tasks.fetch_add(1) + 1;

                mjson::Value sub = mjson::Value::make_obj();
                sub.obj["worker_id"] = mjson::Value::make_str(worker_id);
                sub.obj["lease_id"] = mjson::Value::make_str(lease_id);
                sub.obj["puzzle_id"] = mjson::Value::make_str(pz.id);
                sub.obj["improved"] = mjson::Value::make_bool(res.improved);
                sub.obj["best_len"] = mjson::Value::make_int(res.best_len);
                sub.obj["moves"] = mjson::Value::make_uint(res.moves_evaluated);
                sub.obj["schedules_ok"] = mjson::Value::make_uint(res.schedules_ok);
                sub.obj["bnb_rescues"] = mjson::Value::make_uint(res.bnb_rescues);
                sub.obj["elapsed_sec"] = mjson::Value::make_double(res.elapsed_sec);
                sub.obj["best_near_peak"] = mjson::Value::make_int(res.best_near_peak);
                sub.obj["best_near_len"] = mjson::Value::make_int(res.best_near_len);
                if (res.improved) {
                    sub.obj["program"] = dump_program_json(res.best_program);
                }
                mjson::Value earr = mjson::Value::make_arr();
                for (const auto& el : res.elites) {
                    mjson::Value eo = mjson::Value::make_obj();
                    eo.obj["length"] = mjson::Value::make_int(el.length);
                    eo.obj["value_hash"] = mjson::Value::make_str(std::to_string(el.value_hash));
                    eo.obj["program"] = dump_program_json(el.program);
                    earr.arr.push_back(std::move(eo));
                }
                sub.obj["elites"] = std::move(earr);

                auto sr = http_request(host, port, "POST", "/api/submit", mjson::dump(sub), 20000);
                double rate = res.elapsed_sec > 0.01 ? (double)res.moves_evaluated / res.elapsed_sec : 0.0;
                char msg[256];
                if (res.improved) {
                    std::snprintf(msg, sizeof(msg),
                        "[T%02d] ★★★ %s [%s] %d -> %d (-%d步!) | %.0f moves/s | seed=%llu",
                        tid, pz.id.c_str(), sp.strategy.c_str(), res.start_len, res.best_len,
                        res.start_len - res.best_len, rate, (unsigned long long)sp.seed_start);
                } else {
                    std::snprintf(msg, sizeof(msg),
                        "[T%02d] #%d %s [%s] len=%d elites=%zu moves=%llu (%.0f/s) seed=%llu",
                        tid, done_n, pz.id.c_str(), sp.strategy.c_str(), res.best_len,
                        res.elites.size(), (unsigned long long)res.moves_evaluated, rate,
                        (unsigned long long)sp.seed_start);
                }
                log_line(msg);
                (void)sr;
            }
        });
    }

    for (auto& th : pool) if (th.joinable()) th.join();
    g_stop.store(true);
    if (hb_thread.joinable()) hb_thread.join();

    mjson::Value dreq = mjson::Value::make_obj();
    dreq.obj["worker_id"] = mjson::Value::make_str(worker_id);
    http_request(host, port, "POST", "/api/deregister", mjson::dump(dreq), 3000);
    log_line("已安全断开主机连接并释放所有未完成租约，再见!");

#ifdef _WIN32
    WSACleanup();
#endif
    return 0;
}
