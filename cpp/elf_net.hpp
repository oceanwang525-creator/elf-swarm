/*
 * elf_net.hpp - what the program needs from the system: sockets, HTTP, finding the host in the local network,
 * names, hardware, and programs as JSON. The same for Windows, macOS and Linux.
 */
#pragma once

#ifdef _WIN32
  #define _WINSOCK_DEPRECATED_NO_WARNINGS
  #include <winsock2.h>
  #include <ws2tcpip.h>
  #include <windows.h>
  #include <shellapi.h>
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

static std::string g_key;                       // only for a host that is reached over a public address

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

// Names with Chinese characters: Windows gives them in the code page of the system, the host needs UTF-8.
static std::vector<std::string> utf8_args(int argc, char** argv) {
    std::vector<std::string> out(argv, argv + argc);
#ifdef _WIN32
    int n = 0;
    if (LPWSTR* w = CommandLineToArgvW(GetCommandLineW(), &n)) {
        out.clear();
        for (int i = 0; i < n; ++i) {
            char buf[1024] = {0};
            WideCharToMultiByte(CP_UTF8, 0, w[i], -1, buf, sizeof(buf) - 1, nullptr, nullptr);
            out.emplace_back(buf);
        }
        LocalFree(w);
    }
#endif
    return out;
}

static std::string get_hostname_str() {
    char buf[256] = {0};
#ifdef _WIN32
    wchar_t w[128] = {0};
    DWORD sz = 127;
    if (GetComputerNameW(w, &sz) && WideCharToMultiByte(CP_UTF8, 0, w, -1, buf, sizeof(buf) - 1, nullptr, nullptr) > 1) return std::string(buf);
    return "WindowsPC";
#else
    if (gethostname(buf, sizeof(buf) - 1) == 0 && buf[0]) return std::string(buf);
    return "MacNode";
#endif
}

struct DiscoveredHost {
    bool found = false;
    std::string ip, version;                                                       // version: empty for a host older than 3.0
    int port = 18765;
    int score = 0;
};

// Asks the local network for hosts. Of those that answer it takes a new one before an old one, and then the one with the best score.
static DiscoveredHost discover_lan_host(int udp_port = 18766, int timeout_ms = 1200) {
    DiscoveredHost res;
    sock_t sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock == BAD_SOCK) return res;
    int bcast = 1;
    setsockopt(sock, SOL_SOCKET, SO_BROADCAST, (const char*)&bcast, sizeof(bcast));

    sockaddr_in dst{};
    dst.sin_family = AF_INET;
    dst.sin_port = htons((uint16_t)udp_port);
    dst.sin_addr.s_addr = INADDR_BROADCAST;

    const char* ping = "ELF_SWARM_DISCOVER";
    sendto(sock, ping, (int)std::strlen(ping), 0, (sockaddr*)&dst, sizeof(dst));

    const auto until = std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
    while (true) {
        const int left = (int)std::chrono::duration_cast<std::chrono::milliseconds>(until - std::chrono::steady_clock::now()).count();
        if (left <= 0) break;
        set_sock_timeout(sock, SO_RCVTIMEO, left);
        char buf[1024] = {0}, from[64] = {0};
        sockaddr_in src{};
        socklen_t srclen = sizeof(src);
        const int n = (int)recvfrom(sock, buf, sizeof(buf) - 1, 0, (sockaddr*)&src, &srclen);
        mjson::Value j;
        if (n <= 0) break;
        if (!mjson::parse(buf, j) || j.type != mjson::Value::OBJ) continue;
        DiscoveredHost d;
        d.found = true;
        d.ip = inet_ntop(AF_INET, &src.sin_addr, from, sizeof(from)) ? from : j.at("host").as_str("");          // it has answered from there, so it can be reached there
        d.port = (int)j.at("port").as_i64(18765);
        d.score = (int)j.at("score").as_i64(0);
        d.version = j.at("version").as_str("");
        const int newer = (int)!d.version.empty() - (int)!res.version.empty();
        if (!res.found || newer > 0 || (newer == 0 && d.score < res.score)) res = d;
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
        << (g_key.empty() ? "" : "X-Elf-Key: " + g_key + "\r\n")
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
