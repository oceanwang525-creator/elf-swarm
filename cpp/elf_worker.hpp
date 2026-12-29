/*
 * elf_worker.hpp - computes for a host: fetches tasks, solves them on all threads, hands in the results.
 * It knows nothing about windows and consoles; whoever starts it reads `cells`, `team` and `say` and shows them.
 */
#pragma once

#include <deque>
#include <functional>
#include <map>
#include <memory>

#include "elf_net.hpp"

using Clock = std::chrono::steady_clock;

// Settings and results that could not be handed in are kept in the current folder.
static const char* SETTINGS = "elf_worker.ini";
static const char* UNSENT = "elf_worker_unsent.jsonl";

static std::map<std::string, std::string> load_settings() {
    std::map<std::string, std::string> out;
    std::ifstream f(SETTINGS);
    for (std::string line; std::getline(f, line); ) {
        while (!line.empty() && (line.back() == '\r' || line.back() == ' ')) line.pop_back();
        const size_t eq = line.find('=');
        if (eq != std::string::npos) out[line.substr(0, eq)] = line.substr(eq + 1);
    }
    return out;
}

static void save_settings(const std::map<std::string, std::string>& more) {
    auto all = load_settings();
    for (const auto& [k, v] : more) { if (v.empty()) all.erase(k); else all[k] = v; }
    std::ofstream f(SETTINGS);
    for (const auto& [k, v] : all) f << k << "=" << v << "\n";
}

// Computes with everything that nobody else needs: other programs go first, but no core is slowed down or left idle.
static void be_polite() {
#ifdef _WIN32
    SetPriorityClass(GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS);
    struct { ULONG version, control, state; } full_speed{1, 1, 0};                 // PROCESS_POWER_THROTTLING_STATE
    using set_t = BOOL(WINAPI*)(HANDLE, int, LPVOID, DWORD);
    if (HMODULE k = GetModuleHandleA("kernel32.dll"))
        if (auto set = (set_t)(void*)GetProcAddress(k, "SetProcessInformation")) set(GetCurrentProcess(), 4, &full_speed, sizeof(full_speed));
#else
    if (nice(5) == -1) { /* not allowed: goes on with the usual priority */ }
#endif
}

class Worker {
public:
    enum Link { CONNECTING, ONLINE, LOST, DENIED };                                // DENIED: the host wants the key
    enum Kind { NOTE, WIN, TROUBLE, TASK };
    enum State { WAITS, COMPUTES, RESTS };

    struct Cell {                                                                  // what one thread is doing
        int state = WAITS, steps = 0;
        std::string puzzle, kind, strategy;
        double seconds = 0;
        Clock::time_point since = Clock::now();
    };
    struct Team {                                                                  // what the host tells about everybody
        int64_t score = 0, saved_24h = 0, computers = 0, threads = 0, my_wins = 0, my_saved = 0, my_tasks = 0, last_win = 0;
        int max_threads = -1;
        double speed = 0;
        bool paused = false;
        std::string queen;
    };

    std::string host, name = "PC";
    int port = 18765, max_tasks = 0;
    HardwareInfo hw;
    std::function<void(Kind, const std::string&)> say = [](Kind, const std::string&) {};

    ~Worker() { finish(); }

    void start(int threads) {
        const int most = std::max(threads, std::max(1, (int)std::thread::hardware_concurrency()));
        want_ = std::max(1, std::min(threads, 256));
        cells_.assign((size_t)most, Cell{});
        for (int i = 0; i < most; ++i) cut_.push_back(std::make_unique<std::atomic<bool>>(false));
        began_ = Clock::now();
        boss_ = std::thread([this] { live(); });
        for (int i = 0; i < most; ++i) pool_.emplace_back([this, i] { work(i); });
    }

    // Asks everything to stop; finish() waits for it.
    void stop() {
        stop_ = true;
        for (auto& c : cut_) *c = true;
    }
    void finish() {
        if (!boss_.joinable()) return;
        stop();
        for (auto& t : pool_) if (t.joinable()) t.join();
        boss_.join();
        if (!id().empty()) {
            mjson::Value v = mjson::Value::make_obj();
            v.obj["worker_id"] = mjson::Value::make_str(id());
            http_request(host, port, "POST", "/api/deregister", mjson::dump(v), 3000);
        }
        pool_.clear();
    }
    bool stopped() const { return stop_; }

    // Threads above the number stop their tasks at once and hand in what they have.
    void set_threads(int n) {
        want_ = std::max(1, std::min(n, (int)cells_.size()));
        for (size_t i = 0; i < cut_.size(); ++i) if ((int)i >= want_) *cut_[i] = true;
    }
    void set_pause(bool on) {
        pause_ = on;
        if (on) for (auto& c : cut_) *c = true;
    }
    int threads() const { return want_; }
    int most_threads() const { return (int)cells_.size(); }
    bool paused() const { return pause_; }
    int link() const { return link_; }
    int tasks() const { return tasks_; }
    uint64_t moves() const { return moves_; }

    std::vector<Cell> cells() { std::lock_guard<std::mutex> lk(mtx_); return cells_; }
    Team team() { std::lock_guard<std::mutex> lk(mtx_); return team_; }

    // Attempts per second of all threads together, over the last minute.
    double rate() {
        std::lock_guard<std::mutex> lk(mtx_);
        const auto now = Clock::now();
        while (!lately_.empty() && now - lately_.front().first > std::chrono::seconds(60)) lately_.pop_front();
        double sum = 0;
        for (const auto& [t, m] : lately_) sum += (double)m;
        return sum / std::max(5.0, std::min(60.0, std::chrono::duration<double>(now - began_).count()));
    }

private:
    std::atomic<bool> stop_{false}, pause_{false};
    std::atomic<int> want_{1}, link_{CONNECTING}, tasks_{0}, others_{0};           // others_: new programs of the same length
    std::atomic<uint64_t> moves_{0};
    std::vector<std::unique_ptr<std::atomic<bool>>> cut_;                          // one for each thread: end this task now
    std::vector<std::thread> pool_;
    std::thread boss_;
    std::mutex mtx_, id_mtx_, file_mtx_;
    std::vector<Cell> cells_;
    Team team_;
    std::string id_;
    std::deque<std::pair<Clock::time_point, uint64_t>> lately_;
    Clock::time_point began_ = Clock::now();

    std::string id() { std::lock_guard<std::mutex> lk(id_mtx_); return id_; }
    void rest(int ms, int slot = -1) {                                             // ends early when the program stops
        for (int t = 0; t < ms && !stop_ && !(slot >= 0 && slot >= want_); t += 100) sleep_ms(100);
    }
    void show(int slot, const Cell& c) { std::lock_guard<std::mutex> lk(mtx_); cells_[(size_t)slot] = c; }

    // Tells the host about this computer; again if the host does not know us any more (`old`), for example after it was set up anew.
    void enroll(const std::string& old) {
        std::lock_guard<std::mutex> lk(id_mtx_);
        if (id_ != old) return;                                                    // another thread was faster
        for (bool told = false; !stop_; ) {
            mjson::Value v = mjson::Value::make_obj();
            v.obj["name"] = mjson::Value::make_str(name);
            v.obj["cpu_cores"] = mjson::Value::make_int((int)std::thread::hardware_concurrency());
            v.obj["threads"] = mjson::Value::make_int(want_);
            v.obj["gpu_name"] = mjson::Value::make_str(hw.gpu_name);
            v.obj["gpu_vram_mb"] = mjson::Value::make_int(hw.vram_mb);
            v.obj["version"] = mjson::Value::make_str("cpp20-v3.0-" + hw.platform);
            auto r = http_request(host, port, "POST", "/api/register", mjson::dump(v), 10000);
            mjson::Value a;
            if (r.status == 200 && mjson::parse(r.body, a) && a.has("worker_id")) {
                id_ = a.at("worker_id").as_str();
                link_ = ONLINE;
                { std::lock_guard<std::mutex> lk2(mtx_); team_.score = a.at("current_score").as_i64(0); }
                say(NOTE, "已连接主机 " + host + "，当前总分 " + grouped(a.at("current_score").as_i64(0)) + " 步，" + std::to_string(want_.load()) + " 个线程开始计算");
                return;
            }
            const bool denied = r.status == 401 || r.status == 403;
            link_ = denied ? DENIED : old.empty() ? CONNECTING : LOST;
            if (!told) say(TROUBLE, denied ? "主机要求密钥（主机上的 state/key.txt）" : "主机 " + host + ":" + std::to_string(port) + " 还没有回应，会一直自动重试");
            told = true;
            rest(3000);
        }
    }

    bool hand_in(const std::string& body) {
        auto r = http_request(host, port, "POST", "/api/submit", body, 20000);
        mjson::Value a;
        if (r.status == 200 && mjson::parse(r.body, a)) others_ += (int)a.at("elites_added").as_i64(0);
        return r.status == 200 || r.status == 400;                                 // 400: the host has seen it and does not want it
    }

    void send_unsent() {
        std::lock_guard<std::mutex> lk(file_mtx_);
        std::ifstream f(UNSENT);
        if (!f) return;
        std::vector<std::string> keep;
        int sent = 0;
        for (std::string line; std::getline(f, line); ) {
            if (line.empty()) continue;
            if (hand_in(line)) ++sent; else keep.push_back(line);
        }
        f.close();
        std::remove(UNSENT);
        if (!keep.empty()) { std::ofstream o(UNSENT); for (const auto& k : keep) o << k << "\n"; }
        if (sent) say(NOTE, "补交了上次没送到的 " + std::to_string(sent) + " 个结果");
    }

    // Signs of life, and the news of the host.
    void live() {
        enroll("");
        if (!stop_) send_unsent();
        auto told = Clock::now();
        int every = 1, tasks0 = tasks_, others0 = others_;
        for (int quiet = 0; !stop_; ) {
            if (Clock::now() - told >= std::chrono::minutes(every) && tasks_ > tasks0) {       // the first sum after a minute, then every ten
                say(NOTE, "最近 " + std::to_string(every) + " 分钟做完 " + std::to_string(tasks_ - tasks0) + " 批，找到 " + std::to_string(others_ - others0) + " 个新的等长解");
                told = Clock::now(); every = 10; tasks0 = tasks_; others0 = others_;
            }
            const std::string me = id();
            mjson::Value v = mjson::Value::make_obj(), a;
            v.obj["worker_id"] = mjson::Value::make_str(me);
            v.obj["total_moves"] = mjson::Value::make_uint(moves_);
            auto r = http_request(host, port, "POST", "/api/heartbeat", mjson::dump(v), 8000);
            if (r.status == 200 && mjson::parse(r.body, a)) {
                if (link_ == LOST) say(NOTE, "主机又连上了");
                link_ = ONLINE;
                quiet = 0;
                if (!a.at("ok").as_bool(true)) enroll(me);
                else if (a.has("score")) take(a);
            } else if (++quiet == 2 && link_ == ONLINE) {
                link_ = LOST;
                say(TROUBLE, "和主机失去联系，结果会先留着，连上就交");
            }
            rest(6000);
        }
    }

    void take(const mjson::Value& a) {
        Team t;
        t.score = a.at("score").as_i64(0); t.saved_24h = a.at("saved_24h").as_i64(0);
        t.computers = a.at("computers").as_i64(0); t.threads = a.at("threads").as_i64(0);
        t.my_wins = a.at("my_wins").as_i64(0); t.my_saved = a.at("my_saved").as_i64(0); t.my_tasks = a.at("my_tasks").as_i64(0);
        t.max_threads = (int)a.at("max_threads").as_i64(-1); t.speed = a.at("speed").as_double(0);
        t.paused = a.at("paused").as_bool(false); t.queen = a.at("queen").as_str("");
        const auto& w = a.at("last_win");
        t.last_win = w.at("id").as_i64(0);
        int64_t before;
        { std::lock_guard<std::mutex> lk(mtx_); before = team_.last_win; team_ = t; }
        const std::string who = w.at("worker_name").as_str("");
        if (before && t.last_win > before && who != name)
            say(WIN, who + " 找到更短的解：题 " + number_of(w.at("puzzle_id").as_str("")) + "，" + std::to_string(w.at("old_steps").as_i64(0)) + " → " + std::to_string(w.at("new_steps").as_i64(0)));
    }

    static std::string grouped(int64_t v) {                                        // 123456 -> 123,456
        std::string s = std::to_string(v);
        for (int i = (int)s.size() - 3; i > 0; i -= 3) s.insert((size_t)i, ",");
        return s;
    }
    static std::string number_of(const std::string& id) {                          // scored_0865 -> 865
        size_t p = id.find_last_of('_');
        std::string s = p == std::string::npos ? id : id.substr(p + 1);
        while (s.size() > 1 && s[0] == '0') s.erase(0, 1);
        return s;
    }

    void work(int slot) {
        elf::ElfSolver solver;
        while (!stop_) {
            if (slot >= want_ || pause_) {
                Cell c; c.state = RESTS; show(slot, c);
                sleep_ms(200);
                continue;
            }
            const std::string me = id();
            if (me.empty()) { sleep_ms(200); continue; }
            *cut_[(size_t)slot] = false;
            if (slot >= want_ || pause_ || stop_) continue;                        // changed in between
            if (max_tasks > 0 && tasks_ >= max_tasks) { stop(); break; }
            mjson::Value ask = mjson::Value::make_obj(), task;
            ask.obj["worker_id"] = mjson::Value::make_str(me);
            ask.obj["slot"] = mjson::Value::make_int(slot);
            auto r = http_request(host, port, "POST", "/api/lease", mjson::dump(ask), 15000);
            if (r.status != 200 || !mjson::parse(r.body, task)) {
                show(slot, Cell{});
                rest(3000, slot);
                continue;
            }
            if (!task.at("ok").as_bool(false)) {
                if (task.at("error").as_str("").find("register") != std::string::npos) { enroll(me); continue; }
                Cell c; c.state = RESTS; show(slot, c);
                rest(1000 * (int)std::max<int64_t>(1, std::min<int64_t>(60, task.at("wait").as_i64(2))), slot);
                continue;
            }
            solve(slot, solver, task);
        }
        Cell c; c.state = RESTS; show(slot, c);
    }

    void solve(int slot, elf::ElfSolver& solver, const mjson::Value& task) {
        elf::Puzzle pz;
        pz.id = task.at("puzzle_id").as_str();
        pz.registers = (int)task.at("registers").as_i64(48);
        pz.limit = task.at("limit").as_u64(1000000000000000000ULL);
        for (const auto& x : task.at("start").arr) pz.start.push_back(x.as_u64());
        for (const auto& x : task.at("targets").arr) pz.targets.push_back(x.as_u64());
        std::vector<elf::Instr> program;
        if (!parse_program_json(task.at("program"), program)) {
            say(TROUBLE, "看不懂主机给的程序 " + pz.id);
            rest(500);
            return;
        }
        std::vector<std::vector<elf::Instr>> elites;
        if (task.has("elites") && task.at("elites").type == mjson::Value::ARR)
            for (const auto& e : task.at("elites").arr) {
                std::vector<elf::Instr> p;
                if (parse_program_json(e, p)) elites.push_back(std::move(p));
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

        Cell c;
        c.state = COMPUTES; c.puzzle = number_of(pz.id); c.kind = task.at("class").as_str(""); c.strategy = sp.strategy;
        c.steps = (int)program.size(); c.seconds = sp.seconds; c.since = Clock::now();
        show(slot, c);
        if (task.has("score")) { std::lock_guard<std::mutex> lk(mtx_); if (task.at("score").as_i64(0) > 0) team_.score = task.at("score").as_i64(0); }

        auto res = solver.solve(pz, program, elites, sp, cut_[(size_t)slot].get());
        moves_ += res.moves_evaluated;
        const int n = ++tasks_;
        { std::lock_guard<std::mutex> lk(mtx_); lately_.push_back({Clock::now(), res.moves_evaluated}); }

        mjson::Value v = mjson::Value::make_obj(), others = mjson::Value::make_arr();
        v.obj["worker_id"] = mjson::Value::make_str(id());
        v.obj["lease_id"] = mjson::Value::make_str(task.at("lease_id").as_str());
        v.obj["puzzle_id"] = mjson::Value::make_str(pz.id);
        v.obj["improved"] = mjson::Value::make_bool(res.improved);
        v.obj["best_len"] = mjson::Value::make_int(res.best_len);
        v.obj["moves"] = mjson::Value::make_uint(res.moves_evaluated);
        v.obj["schedules_ok"] = mjson::Value::make_uint(res.schedules_ok);
        v.obj["bnb_rescues"] = mjson::Value::make_uint(res.bnb_rescues);
        v.obj["elapsed_sec"] = mjson::Value::make_double(res.elapsed_sec);
        v.obj["best_near_peak"] = mjson::Value::make_int(res.best_near_peak);
        v.obj["best_near_len"] = mjson::Value::make_int(res.best_near_len);
        if (res.improved) v.obj["program"] = dump_program_json(res.best_program);
        for (const auto& el : res.elites) {
            mjson::Value e = mjson::Value::make_obj();
            e.obj["length"] = mjson::Value::make_int(el.length);
            e.obj["value_hash"] = mjson::Value::make_str(std::to_string(el.value_hash));
            e.obj["program"] = dump_program_json(el.program);
            others.arr.push_back(std::move(e));
        }
        v.obj["elites"] = std::move(others);

        if (res.improved) say(WIN, "找到更短的解：题 " + number_of(pz.id) + "，" + std::to_string(res.start_len) + " → " + std::to_string(res.best_len));
        // A result must not get lost because the host or the network is away for a while.
        const std::string body = mjson::dump(v);
        bool sent = hand_in(body);
        for (int k = 0; !sent && !stop_ && (res.improved ? k < 2000 : k < 3); ++k) {
            if (k == 0 && res.improved) say(TROUBLE, "主机暂时连不上，题 " + number_of(pz.id) + " 的新解先留着，连上就交");
            rest(5000);
            sent = hand_in(body);
        }
        if (!sent && res.improved) {
            std::lock_guard<std::mutex> lk(file_mtx_);
            std::ofstream(UNSENT, std::ios::app) << body << "\n";
        }
        char line[256];
        std::snprintf(line, sizeof(line), "#%d 线程%02d %s [%s] %d 步，%zu 个等长解，每秒 %.0f 次，种子 %llu", n, slot, pz.id.c_str(), sp.strategy.c_str(), res.best_len,
                      res.elites.size(), res.elapsed_sec > 0.01 ? (double)res.moves_evaluated / res.elapsed_sec : 0.0, (unsigned long long)sp.seed_start);
        say(TASK, line);
    }
};
