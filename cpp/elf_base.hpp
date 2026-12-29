#pragma once
/*
 * elf_base.hpp - Types, exact replay, pruning and register allocation shared by all solvers.
 */

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <limits>
#include <string>
#include <utility>
#include <vector>

namespace elf {

using U64 = uint64_t;
using U128 = unsigned __int128;

static constexpr int MAX_INSTR = 4096;
static constexpr int MAX_REGS = 64;
static constexpr int MAX_NODES = 1024;
static constexpr uint8_t OP_ADD = 0; // +
static constexpr uint8_t OP_SUB = 1; // -
static constexpr uint8_t OP_MUL = 2; // *
static constexpr uint8_t OP_DIV = 3; // /

struct Instr {
    uint8_t op;
    uint8_t i;
    uint8_t j;
    uint8_t d;
};

struct DagStep {
    uint8_t op;
    U64 a;
    U64 b;
    U64 v;
};

struct Puzzle {
    std::string id;
    int registers = 48;
    U64 limit = 1000000000000000000ULL;
    std::vector<U64> start;
    std::vector<U64> targets;
};

struct SolveParams {
    std::string strategy = "mitm_lns";
    double seconds = 20.0;
    U64 seed_start = 1;
    int seed_count = 1;
    int holdout_k = 2;          // for core_holdout (1..4)
    double p_deep = 0.30;       // probability of 2-helper MITM (lvl3a/lvl3b)
    double p_deep4 = 0.04;      // probability of 3-helper MITM (lvl4) when cut >= 5
    double p_forbid = 0.55;     // probability to forbid removed roots
    double p_up = 0.02;         // uphill acceptance prob in LNS
    double sa_temp = 0.65;      // initial SA temperature
    int slack = 2;              // max steps above best during walk
    int max_elites = 3;         // max distinct equal-length elites to return
};

struct EliteEntry {
    int length = 0;
    U64 value_hash = 0;
    std::vector<Instr> program;
};

struct SolveResult {
    bool improved = false;
    int start_len = 0;
    int best_len = 0;
    U64 moves_evaluated = 0;
    U64 schedules_ok = 0;
    U64 bnb_rescues = 0;
    double elapsed_sec = 0.0;
    std::vector<Instr> best_program;
    std::vector<EliteEntry> elites;
    int best_near_peak = 999;
    int best_near_len = 9999;
};

// Fast xorshift64* PRNG (per-thread)
struct Rng {
    U64 s;
    explicit Rng(U64 seed = 88172645463325252ULL) : s(seed ? seed : 0x9E3779B97F4A7C15ULL) {
        U64 z = (s += 0x9E3779B97F4A7C15ULL);
        z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
        z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
        s = z ^ (z >> 31);
        if (!s) s = 0xD1B54A32D192ED03ULL;
    }
    inline U64 next() {
        s ^= s >> 12;
        s ^= s << 25;
        s ^= s >> 27;
        return s * 0x2545F4914F6CDD1DULL;
    }
    inline int randint(int n) { return n <= 1 ? 0 : (int)((next() >> 32) % (U64)n); }
    inline double uniform() { return (double)(next() >> 11) * (1.0 / 9007199254740992.0); }
};

inline U64 mix64(U64 x) {
    x ^= x >> 30;
    x *= 0xbf58476d1ce4e5b9ULL;
    x ^= x >> 27;
    x *= 0x94d049bb133111ebULL;
    return x ^ (x >> 31);
}

inline U64 isqrt_u64(U64 v) {
    if (v <= 1) return v;
    U64 r = (U64)std::sqrt((double)v);
    while ((U128)(r + 1) * (r + 1) <= v) ++r;
    while ((U128)r * r > v) --r;
    return r;
}

inline bool eval_op(uint8_t op, U64 a, U64 b, U64 limit, U64& out) {
    if (op == OP_ADD) {
        U128 r = (U128)a + b;
        if (r == 0 || r > limit) return false;
        out = (U64)r;
        return true;
    } else if (op == OP_SUB) {
        if (a <= b) return false;
        out = a - b;
        return out <= limit;
    } else if (op == OP_MUL) {
        U128 r = (U128)a * b;
        if (r == 0 || r > limit) return false;
        out = (U64)r;
        return true;
    } else if (op == OP_DIV) {
        if (b == 0 || a % b != 0) return false;
        out = a / b;
        return out >= 1 && out <= limit;
    }
    return false;
}

// Exact VM verification mirroring elf/vm.py 100%
inline bool verify_program(const Puzzle& p, const std::vector<Instr>& prog) {
    if ((int)prog.size() > MAX_INSTR) return false;
    int nreg = p.registers;
    if (nreg <= 0 || nreg > MAX_REGS) return false;
    U64 regs[MAX_REGS];
    bool def[MAX_REGS];
    std::memset(def, 0, sizeof(def));
    for (size_t i = 0; i < p.start.size(); ++i) {
        if ((int)i >= nreg) return false;
        regs[i] = p.start[i];
        def[i] = true;
    }
    std::vector<U64> missing;
    missing.reserve(p.targets.size());
    for (U64 t : p.targets) {
        bool in_start = false;
        for (U64 s : p.start) if (s == t) { in_start = true; break; }
        if (!in_start) missing.push_back(t);
    }
    std::sort(missing.begin(), missing.end());
    missing.erase(std::unique(missing.begin(), missing.end()), missing.end());
    std::vector<uint8_t> hit(missing.size(), 0);
    size_t rem = missing.size();

    for (const auto& ins : prog) {
        if (ins.op > 3 || ins.i >= nreg || ins.j >= nreg || ins.d >= nreg) return false;
        if (!def[ins.i] || !def[ins.j]) return false;
        U64 v = 0;
        if (!eval_op(ins.op, regs[ins.i], regs[ins.j], p.limit, v)) return false;
        regs[ins.d] = v;
        def[ins.d] = true;
        if (rem > 0) {
            auto it = std::lower_bound(missing.begin(), missing.end(), v);
            if (it != missing.end() && *it == v) {
                size_t idx = (size_t)(it - missing.begin());
                if (!hit[idx]) { hit[idx] = 1; --rem; }
            }
        }
    }
    return rem == 0;
}

// O(1)-Clear Generation-Stamped Open-Addressed Flat Hash Map: U64 -> int32_t
struct FlatMap {
    std::vector<U64> keys;
    std::vector<int32_t> vals;
    std::vector<uint32_t> stamps;
    uint32_t mask = 0;
    uint32_t gen = 1;
    int count = 0;

    explicit FlatMap(int bits = 11) { resize_bits(bits); }

    void resize_bits(int bits) {
        size_t sz = (size_t)1 << bits;
        keys.assign(sz, 0);
        vals.assign(sz, -1);
        stamps.assign(sz, 0);
        mask = (uint32_t)(sz - 1);
        gen = 1;
        count = 0;
    }

    // O(1) clear — single integer increment!
    inline void clear() {
        count = 0;
        if (++gen == 0) {
            std::fill(stamps.begin(), stamps.end(), 0);
            gen = 1;
        }
    }

    inline int32_t get(U64 k) const {
        uint32_t h = (uint32_t)((k * 0x9E3779B97F4A7C15ULL) >> 32) & mask;
        while (stamps[h] == gen) {
            if (keys[h] == k) return vals[h];
            h = (h + 1) & mask;
        }
        return -1;
    }

    inline void set(U64 k, int32_t v) {
        if ((count + 1) * 2 >= (int)keys.size()) {
            auto old_k = keys;
            auto old_v = vals;
            auto old_s = stamps;
            uint32_t old_g = gen;
            int bits = 0;
            size_t sz = keys.size() * 2;
            while (((size_t)1 << bits) < sz) ++bits;
            resize_bits(bits);
            for (size_t i = 0; i < old_k.size(); ++i) {
                if (old_s[i] == old_g) set(old_k[i], old_v[i]);
            }
        }
        uint32_t h = (uint32_t)((k * 0x9E3779B97F4A7C15ULL) >> 32) & mask;
        while (stamps[h] == gen) {
            if (keys[h] == k) { vals[h] = v; return; }
            h = (h + 1) & mask;
        }
        stamps[h] = gen;
        keys[h] = k;
        vals[h] = v;
        ++count;
    }
};

// Reusable zero-allocation scratch for prune_dag_fast
struct PruneScratch {
    FlatMap def_idx{11};
    FlatMap is_start{8};
    std::vector<uint8_t> live;
    std::vector<uint8_t> state;
    std::vector<U64> todo;
    std::vector<int> stack;

    PruneScratch() {
        live.reserve(MAX_NODES);
        state.reserve(MAX_NODES);
        todo.reserve(MAX_NODES);
        stack.reserve(MAX_NODES);
    }
};

inline bool prune_dag_fast(const Puzzle& p, const std::vector<DagStep>& in_steps,
                           std::vector<DagStep>& out_steps, PruneScratch& sc,
                           const std::vector<U64>* active_targets = nullptr) {
    int n = (int)in_steps.size();
    sc.def_idx.clear();
    for (int i = 0; i < n; ++i) {
        if (sc.def_idx.get(in_steps[i].v) < 0) sc.def_idx.set(in_steps[i].v, i);
    }
    sc.is_start.clear();
    for (U64 s : p.start) sc.is_start.set(s, 1);

    const std::vector<U64>& tlist = active_targets ? *active_targets : p.targets;
    sc.live.assign(n, 0);
    sc.todo.clear();
    for (U64 t : tlist) {
        if (sc.is_start.get(t) < 0) sc.todo.push_back(t);
    }
    while (!sc.todo.empty()) {
        U64 v = sc.todo.back();
        sc.todo.pop_back();
        if (sc.is_start.get(v) >= 0) continue;
        int idx = sc.def_idx.get(v);
        if (idx < 0) return false;
        if (sc.live[idx]) continue;
        sc.live[idx] = 1;
        sc.todo.push_back(in_steps[idx].a);
        sc.todo.push_back(in_steps[idx].b);
    }

    out_steps.clear();
    sc.state.assign(n, 0);
    sc.stack.clear();
    for (int i = 0; i < n; ++i) {
        if (!sc.live[i] || sc.state[i] == 2) continue;
        sc.stack.push_back(i);
        while (!sc.stack.empty()) {
            int cur = sc.stack.back();
            if (sc.state[cur] == 2) { sc.stack.pop_back(); continue; }
            sc.state[cur] = 1;
            const auto& st = in_steps[cur];
            int ia = (sc.is_start.get(st.a) >= 0) ? -1 : sc.def_idx.get(st.a);
            int ib = (sc.is_start.get(st.b) >= 0) ? -1 : sc.def_idx.get(st.b);
            if (ia >= 0 && sc.state[ia] != 2) {
                if (sc.state[ia] == 1) return false;
                sc.stack.push_back(ia);
                continue;
            }
            if (ib >= 0 && sc.state[ib] != 2) {
                if (sc.state[ib] == 1) return false;
                sc.stack.push_back(ib);
                continue;
            }
            sc.state[cur] = 2;
            out_steps.push_back(st);
            sc.stack.pop_back();
        }
    }
    return true;
}

inline bool prune_dag(const Puzzle& p, const std::vector<DagStep>& in_steps,
                      std::vector<DagStep>& out_steps,
                      const std::vector<U64>* active_targets = nullptr) {
    PruneScratch sc;
    return prune_dag_fast(p, in_steps, out_steps, sc, active_targets);
}

inline std::vector<DagStep> decode_program(const Puzzle& p, const std::vector<Instr>& prog) {
    U64 regs[MAX_REGS];
    std::memset(regs, 0, sizeof(regs));
    FlatMap known(11);
    for (size_t i = 0; i < p.start.size(); ++i) {
        regs[i] = p.start[i];
        known.set(p.start[i], 1);
    }
    std::vector<DagStep> steps;
    steps.reserve(prog.size());
    for (const auto& ins : prog) {
        U64 a = regs[ins.i], b = regs[ins.j], v = 0;
        if (!eval_op(ins.op, a, b, p.limit, v)) break;
        regs[ins.d] = v;
        if (known.get(v) < 0) {
            known.set(v, 1);
            steps.push_back({ins.op, a, b, v});
        }
    }
    return steps;
}

inline U64 dag_value_hash(const std::vector<DagStep>& steps) {
    U64 h = 0x243F6A8885A308D3ULL ^ (U64)steps.size();
    for (const auto& s : steps) h ^= mix64(s.v);
    return h;
}

inline bool allocate_registers(const Puzzle& p, const std::vector<DagStep>& steps,
                               std::vector<Instr>& prog, int* out_peak = nullptr) {
    int n = (int)steps.size();
    int ns = (int)p.start.size();
    int total = ns + n;
    FlatMap v2id(11);
    for (int i = 0; i < ns; ++i) v2id.set(p.start[i], i);
    for (int i = 0; i < n; ++i) v2id.set(steps[i].v, ns + i);

    int uses[MAX_NODES];
    int ia[MAX_NODES], ib[MAX_NODES];
    if (total > MAX_NODES) return false;
    std::memset(uses, 0, total * sizeof(int));
    for (int i = 0; i < n; ++i) {
        ia[i] = v2id.get(steps[i].a);
        ib[i] = v2id.get(steps[i].b);
        if (ia[i] < 0 || ib[i] < 0) return false;
        uses[ia[i]]++;
        uses[ib[i]]++;
    }

    int nreg = p.registers;
    int slot[MAX_NODES];
    for (int i = 0; i < total; ++i) slot[i] = -1;
    int free_regs[MAX_REGS];
    int nfree = 0;
    int live = 0, peak = 0;
    for (int i = 0; i < ns; ++i) {
        if (uses[i] > 0) { slot[i] = i; ++live; }
    }
    peak = live;
    for (int r = nreg - 1; r >= 0; --r) {
        bool used = false;
        for (int i = 0; i < ns; ++i) if (slot[i] == r) { used = true; break; }
        if (!used) free_regs[nfree++] = r;
    }

    prog.clear();
    prog.reserve(n);
    for (int k = 0; k < n; ++k) {
        int a = ia[k], b = ib[k];
        int ra = slot[a], rb = slot[b];
        if (ra < 0 || rb < 0) return false;
        if (--uses[a] == 0) { free_regs[nfree++] = ra; slot[a] = -1; --live; }
        if (--uses[b] == 0) {
            if (b != a) { free_regs[nfree++] = rb; slot[b] = -1; --live; }
        }
        int needed_now = live + 1;
        if (needed_now > peak) peak = needed_now;
        if (nfree == 0) {
            if (out_peak) *out_peak = peak;
            return false;
        }
        int dst = free_regs[--nfree];
        prog.push_back({steps[k].op, (uint8_t)ra, (uint8_t)rb, (uint8_t)dst});
        if (uses[ns + k] > 0) {
            slot[ns + k] = dst;
            ++live;
            if (live > peak) peak = live;
        } else {
            free_regs[nfree++] = dst;
        }
    }
    if (out_peak) *out_peak = peak;
    return true;
}

inline int live_profile(const Puzzle& p, const std::vector<DagStep>& steps, std::vector<int>& prof) {
    int n = (int)steps.size();
    int ns = (int)p.start.size();
    int total = ns + n;
    if (total > MAX_NODES) return 999;
    FlatMap v2id(11);
    for (int i = 0; i < ns; ++i) v2id.set(p.start[i], i);
    for (int i = 0; i < n; ++i) v2id.set(steps[i].v, ns + i);

    int uses[MAX_NODES], ia[MAX_NODES], ib[MAX_NODES];
    std::memset(uses, 0, total * sizeof(int));
    for (int i = 0; i < n; ++i) {
        ia[i] = v2id.get(steps[i].a);
        ib[i] = v2id.get(steps[i].b);
        if (ia[i] < 0 || ib[i] < 0) return 999;
        uses[ia[i]]++;
        uses[ib[i]]++;
    }
    int live = 0;
    for (int i = 0; i < ns; ++i) if (uses[i] > 0) ++live;
    int peak = live;
    prof.resize(n);
    for (int k = 0; k < n; ++k) {
        int a = ia[k], b = ib[k];
        if (--uses[a] == 0) --live;
        if (b != a && --uses[b] == 0) --live;
        int now_live = live + 1;
        prof[k] = now_live;
        if (now_live > peak) peak = now_live;
        if (uses[ns + k] > 0) ++live;
    }
    return peak;
}

// v2.0 Bidirectional Exact Bounded Branch-and-Bound Window Rescue (with Dominant-Free Pruning!)
inline bool run_bnb_window(const Puzzle& p, const std::vector<DagStep>& best_order,
                           bool reverse_dir, std::vector<Instr>& out_prog,
                           int* out_peak = nullptr) {
    int n = (int)best_order.size();
    int ns = (int)p.start.size();
    int total = ns + n;
    if (total > MAX_NODES) return false;
    std::vector<int> prof;
    int cur_pk = live_profile(p, best_order, prof);
    if (cur_pk != p.registers + 1) return false;

    int first_bad = -1, last_bad = -1;
    for (int k = 0; k < n; ++k) {
        if (prof[k] > p.registers) {
            if (first_bad < 0) first_bad = k;
            last_bad = k;
        }
    }
    if (first_bad < 0 || last_bad - first_bad > 54) return false;
    int pad = std::min(20, (62 - (last_bad - first_bad)) / 2);
    if (pad < 4) pad = 4;
    int lo = std::max(0, first_bad - pad);
    int hi = std::min(n, last_bad + pad + 1);
    int W = hi - lo;
    if (W < 2 || W > 64) return false;

    FlatMap wm(11);
    for (int i = 0; i < ns; ++i) wm.set(p.start[i], i);
    for (int i = 0; i < n; ++i) wm.set(best_order[i].v, ns + i);

    int wia[MAX_NODES], wib[MAX_NODES], rem_u[MAX_NODES];
    std::memset(rem_u, 0, total * sizeof(int));
    for (int i = 0; i < n; ++i) {
        wia[i] = wm.get(best_order[i].a);
        wib[i] = wm.get(best_order[i].b);
        rem_u[wia[i]]++;
        rem_u[wib[i]]++;
    }

    int live_in = 0;
    for (int i = 0; i < ns; ++i) if (rem_u[i] > 0) ++live_in;
    for (int k = 0; k < lo; ++k) {
        if (--rem_u[wia[k]] == 0) --live_in;
        if (wib[k] != wia[k] && --rem_u[wib[k]] == 0) --live_in;
        if (rem_u[ns + k] > 0) ++live_in;
    }

    U64 dep_mask[64];
    int win_children[64];
    std::memset(dep_mask, 0, sizeof(dep_mask));
    std::memset(win_children, 0, sizeof(win_children));
    for (int wi = 0; wi < W; ++wi) {
        int k = lo + wi;
        if (wia[k] >= ns + lo && wia[k] < ns + hi) {
            int pwi = wia[k] - ns - lo;
            dep_mask[wi] |= (1ULL << pwi);
            win_children[pwi]++;
        }
        if (wib[k] >= ns + lo && wib[k] < ns + hi && wib[k] != wia[k]) {
            int pwi = wib[k] - ns - lo;
            dep_mask[wi] |= (1ULL << pwi);
            win_children[pwi]++;
        }
    }

    static constexpr uint32_t HSIZE = 1 << 18;
    std::vector<U64> seen(HSIZE, ~0ULL);
    int win_order[64];
    int budget = 320000;
    int cap = p.registers;

    auto dfs = [&](auto&& self, int depth, U64 done_mask, int cur_live) -> bool {
        if (depth == W) return true;
        if (--budget <= 0) return false;
        uint32_t h = (uint32_t)(mix64(done_mask) & (HSIZE - 1));
        if (seen[h] == done_mask) return false;
        seen[h] = done_mask;

        struct Cand { int wi; int delta; int next_live; int key; };
        Cand cands[64];
        int nc = 0;
        int forced_ci = -1;

        for (int wi = 0; wi < W; ++wi) {
            if (done_mask & (1ULL << wi)) continue;
            if ((dep_mask[wi] & done_mask) != dep_mask[wi]) continue;
            int k = lo + wi;
            int a = wia[k], b = wib[k];
            int frees = 0;
            if (a == b) { if (rem_u[a] == 2) frees = 1; }
            else {
                if (rem_u[a] == 1) frees++;
                if (rem_u[b] == 1) frees++;
            }
            int after_read = cur_live - frees;
            if (after_read + 1 > cap) continue;
            int nl = after_read + (rem_u[ns + k] > 0 ? 1 : 0);
            if (nl > cap) continue;
            int delta = nl - cur_live;
            // Dominant-free pruning: frees >=1 register AND has 0 users after (pure sink!)
            if (delta < 0 && rem_u[ns + k] == 0) {
                forced_ci = nc;
            }
            int tie = reverse_dir ? (W - wi) : wi;
            cands[nc++] = {wi, delta, nl, delta * 256 + tie};
        }
        if (nc == 0) return false;

        if (forced_ci >= 0) {
            int wi = cands[forced_ci].wi;
            int k = lo + wi;
            rem_u[wia[k]]--;
            rem_u[wib[k]]--;
            win_order[depth] = k;
            bool ok = self(self, depth + 1, done_mask | (1ULL << wi), cands[forced_ci].next_live);
            rem_u[wia[k]]++;
            rem_u[wib[k]]++;
            return ok;
        }

        std::sort(cands, cands + nc, [](const Cand& x, const Cand& y) { return x.key < y.key; });
        for (int ci = 0; ci < nc; ++ci) {
            int wi = cands[ci].wi;
            int k = lo + wi;
            rem_u[wia[k]]--;
            rem_u[wib[k]]--;
            win_order[depth] = k;
            if (self(self, depth + 1, done_mask | (1ULL << wi), cands[ci].next_live)) return true;
            rem_u[wia[k]]++;
            rem_u[wib[k]]++;
            if (budget <= 0) return false;
        }
        return false;
    };

    if (dfs(dfs, 0, 0ULL, live_in)) {
        std::vector<DagStep> cand = best_order;
        for (int wi = 0; wi < W; ++wi) cand[lo + wi] = best_order[win_order[wi]];
        int pk = 999;
        if (allocate_registers(p, cand, out_prog, &pk)) {
            if (out_peak) *out_peak = pk;
            return true;
        }
    }
    return false;
}

inline bool schedule_dag(const Puzzle& p, const std::vector<DagStep>& steps,
                         std::vector<Instr>& out_prog, Rng& rng,
                         int attempts = 12, bool allow_bnb = true,
                         int* out_best_peak = nullptr, U64* bnb_wins = nullptr) {
    int n = (int)steps.size();
    if (n == 0) { out_prog.clear(); if (out_best_peak) *out_best_peak = 0; return true; }
    int ns = (int)p.start.size();
    int total = ns + n;
    if (total > MAX_NODES) return false;
    int best_peak = 999;

    int pk = 999;
    if (allocate_registers(p, steps, out_prog, &pk)) {
        if (out_best_peak) *out_best_peak = pk;
        return true;
    }
    if (pk < best_peak) best_peak = pk;

    FlatMap v2id(11);
    for (int i = 0; i < ns; ++i) v2id.set(p.start[i], i);
    for (int i = 0; i < n; ++i) v2id.set(steps[i].v, ns + i);
    std::vector<int> ia(n), ib(n);
    std::vector<std::vector<int>> users(total);
    for (int i = 0; i < n; ++i) {
        ia[i] = v2id.get(steps[i].a);
        ib[i] = v2id.get(steps[i].b);
        if (ia[i] < 0 || ib[i] < 0) return false;
        users[ia[i]].push_back(i);
        if (ib[i] != ia[i]) users[ib[i]].push_back(i);
    }

    std::vector<DagStep> best_order = steps;
    std::vector<DagStep> cand(n);

    for (int att = 0; att < attempts; ++att) {
        double noise = (att < 2) ? 0.0 : (0.14 + 0.12 * (att % 6));
        if (att % 2 == 0) {
            std::vector<int> rem_users(n);
            std::vector<int> choices;
            choices.reserve(n);
            for (int i = 0; i < n; ++i) {
                rem_users[i] = (int)users[ns + i].size();
                if (rem_users[i] == 0) choices.push_back(i);
            }
            std::vector<uint8_t> live(total, 0);
            std::vector<int> rev_order;
            rev_order.reserve(n);
            std::vector<int> rem_use_all(total, 0);
            for (int u = 0; u < total; ++u) rem_use_all[u] = (int)users[u].size();

            while (!choices.empty()) {
                int best_pos = 0;
                double best_score = 1e18;
                for (int ci = 0; ci < (int)choices.size(); ++ci) {
                    int idx = choices[ci];
                    int a = ia[idx], b = ib[idx];
                    int extra = (live[a] ? 0 : 1) + ((b != a && !live[b]) ? 1 : 0) - (live[ns + idx] ? 1 : 0);
                    int soon = (rem_use_all[a] == 1 ? 1 : 0) + ((b != a && rem_use_all[b] == 1) ? 1 : 0);
                    double sc = 3.0 * extra - 0.65 * soon - (double)idx / (double)n;
                    if (noise > 0.0) sc += noise * rng.uniform();
                    if (sc < best_score) { best_score = sc; best_pos = ci; }
                }
                int idx = choices[best_pos];
                choices[best_pos] = choices.back();
                choices.pop_back();
                rev_order.push_back(idx);
                if (live[ns + idx]) live[ns + idx] = 0;
                int a = ia[idx], b = ib[idx];
                if (!live[a]) live[a] = 1;
                if (!live[b]) live[b] = 1;
                rem_use_all[a]--;
                if (b != a) rem_use_all[b]--;
                if (a >= ns && --rem_users[a - ns] == 0) choices.push_back(a - ns);
                if (b != a && b >= ns && --rem_users[b - ns] == 0) choices.push_back(b - ns);
            }
            if ((int)rev_order.size() == n) {
                for (int i = 0; i < n; ++i) cand[i] = steps[rev_order[n - 1 - i]];
                if (allocate_registers(p, cand, out_prog, &pk)) {
                    if (out_best_peak) *out_best_peak = pk;
                    return true;
                }
                if (pk < best_peak) { best_peak = pk; best_order = cand; }
            }
        } else {
            std::vector<int> indeg(n, 0), rem_uses(total, 0);
            for (int i = 0; i < n; ++i) {
                if (ia[i] >= ns) indeg[i]++;
                if (ib[i] >= ns && ib[i] != ia[i]) indeg[i]++;
                rem_uses[ia[i]]++;
                rem_uses[ib[i]]++;
            }
            std::vector<int> ready, fwd;
            ready.reserve(n);
            fwd.reserve(n);
            for (int i = 0; i < n; ++i) if (indeg[i] == 0) ready.push_back(i);
            while (!ready.empty()) {
                int best_pos = 0;
                double best_score = 1e18;
                for (int ci = 0; ci < (int)ready.size(); ++ci) {
                    int idx = ready[ci];
                    int a = ia[idx], b = ib[idx];
                    int frees = 0;
                    if (a == b) { if (rem_uses[a] == 2) frees = 1; }
                    else {
                        if (rem_uses[a] == 1) frees++;
                        if (rem_uses[b] == 1) frees++;
                    }
                    int creates = (users[ns + idx].empty()) ? 0 : 1;
                    int delta = creates - frees;
                    double sc = 3.0 * delta + 0.15 * (double)users[ns + idx].size() + (double)idx / (double)(n * 4);
                    if (noise > 0.0) sc += noise * rng.uniform();
                    if (sc < best_score) { best_score = sc; best_pos = ci; }
                }
                int idx = ready[best_pos];
                ready[best_pos] = ready.back();
                ready.pop_back();
                fwd.push_back(idx);
                rem_uses[ia[idx]]--;
                rem_uses[ib[idx]]--;
                for (int u : users[ns + idx]) {
                    if (--indeg[u] == 0) ready.push_back(u);
                }
            }
            if ((int)fwd.size() == n) {
                for (int i = 0; i < n; ++i) cand[i] = steps[fwd[i]];
                if (allocate_registers(p, cand, out_prog, &pk)) {
                    if (out_best_peak) *out_best_peak = pk;
                    return true;
                }
                if (pk < best_peak) { best_peak = pk; best_order = cand; }
            }
        }
    }

    // Bidirectional (Forward + Reverse) Exact 49->48 Bounded BnB Rescue!
    if (allow_bnb && best_peak == p.registers + 1) {
        if (run_bnb_window(p, best_order, false, out_prog, &pk) ||
            run_bnb_window(p, best_order, true, out_prog, &pk)) {
            if (out_best_peak) *out_best_peak = pk;
            if (bnb_wins) (*bnb_wins)++;
            return true;
        }
    }

    if (out_best_peak) *out_best_peak = best_peak;
    return false;
}

} // namespace elf
