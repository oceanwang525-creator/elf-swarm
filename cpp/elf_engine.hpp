#pragma once
/*
 * elf_engine.hpp (v2.0) - High-Performance Thread-Safe C++20 Multi-Strategy Solver
 * for Kaggle Santa 2026 "The Elf Calculator".
 *
 * v2.0 Algorithmic & Performance Breakthroughs:
 *   - O(1) Generation-Stamped FlatMap (1-instruction clear(), zero memset/alloc in inner loop)
 *   - Zero-Allocation Reusable PruneScratch & WorkGraph buffers
 *   - Exact 1/2/3/4-Step Synthesis: lvl2, lvl3a (chain), lvl3b (MITM), lvl4 (3-helper MITM)
 *   - Native C++20 Exact Single-Cut & Pair-Cut Algebraic Cone Closure across multi-parent elites
 *   - Cone-Weighted Target Holdout + Shared-Helper Multi-Target Simultaneous Rebuild
 *   - Bidirectional (Forward + Reverse) Exact 49->48 BnB Register Scheduler with Dominant-Free Pruning
 *   - 100% Thread-Safe (zero global mutable state), 100% Exact VM Replay Verification
 */

#include "elf_base.hpp"

namespace elf {

// ---------------------------------------------------------------------------
// Pair-Index Hash Table for O(1) 1-step & Meet-in-the-Middle 2/3/4-step Lookup
// ---------------------------------------------------------------------------
struct PairEntry {
    U64 v;
    int32_t next;
    uint16_t a;
    uint16_t b;
    uint8_t op;
};

struct PairTab {
    std::vector<int32_t> head;
    std::vector<int32_t> touch;
    std::vector<PairEntry> entries;
    uint32_t mask = 0;
    int bits = 0;
    bool track = false;

    void reset(int want_bits, bool use_track) {
        if (bits != want_bits) {
            bits = want_bits;
            size_t sz = (size_t)1 << bits;
            head.assign(sz, 0);
            mask = (uint32_t)(sz - 1);
            touch.clear();
        } else if (!use_track) {
            std::fill(head.begin(), head.end(), 0);
        } else {
            for (int32_t h : touch) head[h] = 0;
            touch.clear();
        }
        track = use_track;
        entries.clear();
        entries.push_back({0, 0, 0, 0, 0});
    }

    inline void add(U64 v, int a, int b, uint8_t op) {
        uint32_t h = (uint32_t)((v * 0x9E3779B97F4A7C15ULL) >> (64 - bits)) & mask;
        int32_t idx = (int32_t)entries.size();
        if (track && head[h] == 0) touch.push_back((int32_t)h);
        entries.push_back({v, head[h], (uint16_t)a, (uint16_t)b, op});
        head[h] = idx;
    }

    inline void add_pair(const U64* vals, int i, int j, U64 limit) {
        int a = i, b = j;
        if (vals[a] < vals[b]) std::swap(a, b);
        U64 x = vals[a], y = vals[b];
        if ((U128)x + y <= limit) add(x + y, a, b, OP_ADD);
        if (x > y) add(x - y, a, b, OP_SUB);
        if (y > 1) {
            U128 prod = (U128)x * y;
            if (prod <= limit) add((U64)prod, a, b, OP_MUL);
            if (x % y == 0) add(x / y, a, b, OP_DIV);
        }
    }
};

struct InvOp {
    U64 u;
    uint8_t op;
    uint8_t uf; // 1 => u op x = w, 0 => x op u = w
};

inline int get_inverses(U64 w, U64 x, U64 limit, InvOp out[6]) {
    int k = 0;
    if (w > x) out[k++] = {w - x, OP_ADD, 1};
    if (x > w) out[k++] = {x - w, OP_SUB, 0};
    if ((U128)w + x <= limit) out[k++] = {w + x, OP_SUB, 1};
    if (x > 1 && w % x == 0) out[k++] = {w / x, OP_MUL, 1};
    if (x > w && w > 0 && x % w == 0) out[k++] = {x / w, OP_DIV, 0};
    if (x > 1 && (U128)w * x <= limit) out[k++] = {(U64)((U128)w * x), OP_DIV, 1};
    return k;
}

struct RStep {
    U64 v;
    int a; // >=0 slot index, <0 => -1-step_k inside same Recipe
    int b;
    uint8_t op;
};

struct Recipe {
    int len = 0;
    RStep s[4];
};

// ---------------------------------------------------------------------------
// Thread-local Multi-Strategy Solver Context (v2.0)
// ---------------------------------------------------------------------------
class ElfSolver {
public:
    SolveResult solve(const Puzzle& p,
                      const std::vector<Instr>& start_prog,
                      const std::vector<std::vector<Instr>>& elite_progs,
                      const SolveParams& params,
                      const std::atomic<bool>* stop_flag = nullptr) {
        auto t0 = std::chrono::steady_clock::now();
        SolveResult res;
        res.start_len = (int)start_prog.size();
        res.best_len = res.start_len;
        res.best_program = start_prog;

        if (!verify_program(p, start_prog)) {
            res.elapsed_sec = elapsed(t0);
            return res;
        }

        Rng rng(params.seed_start * 0x9E3779B97F4A7C15ULL ^ 0xA0761D6478BD642FULL);
        std::vector<DagStep> base_dag = decode_program(p, start_prog);
        std::vector<DagStep> pruned;
        if (prune_dag_fast(p, base_dag, pruned, prune_sc) && !pruned.empty()) {
            base_dag = std::move(pruned);
        }

        if ((int)base_dag.size() < res.best_len) {
            std::vector<Instr> pg;
            if (schedule_dag(p, base_dag, pg, rng, 16, true, nullptr, &res.bnb_rescues) &&
                verify_program(p, pg) && (int)pg.size() < res.best_len) {
                res.best_len = (int)pg.size();
                res.best_program = pg;
                res.improved = true;
            }
        }

        U64 base_hash = dag_value_hash(base_dag);
        std::vector<U64> seen_elites;
        seen_elites.push_back(base_hash);

        auto record_candidate = [&](const std::vector<DagStep>& cand_dag, bool allow_bnb) -> bool {
            int clen = (int)cand_dag.size();
            if (clen > res.best_len) return false;
            int pk = 999;
            std::vector<Instr> pg;
            bool ok = schedule_dag(p, cand_dag, pg, rng, clen < res.best_len ? 20 : 6,
                                   allow_bnb && clen < res.best_len, &pk, &res.bnb_rescues);
            if (!ok) {
                if (clen < res.best_len && pk < res.best_near_peak) {
                    res.best_near_peak = pk;
                    res.best_near_len = clen;
                }
                return false;
            }
            if (!verify_program(p, pg)) return false;
            res.schedules_ok++;
            if ((int)pg.size() < res.best_len) {
                res.best_len = (int)pg.size();
                res.best_program = pg;
                res.improved = true;
                seen_elites.clear();
                seen_elites.push_back(dag_value_hash(cand_dag));
                res.elites.clear();
                return true;
            } else if ((int)pg.size() == res.best_len && (int)res.elites.size() < params.max_elites) {
                U64 h = dag_value_hash(cand_dag);
                if (std::find(seen_elites.begin(), seen_elites.end(), h) == seen_elites.end()) {
                    seen_elites.push_back(h);
                    res.elites.push_back({(int)pg.size(), h, std::move(pg)});
                }
            }
            return false;
        };

        auto deadline = t0 + std::chrono::duration<double>(std::max(0.1, params.seconds));
        auto is_stopped = [&]() {
            if (stop_flag && stop_flag->load(std::memory_order_relaxed)) return true;
            return std::chrono::steady_clock::now() >= deadline;
        };

        if (params.strategy == "recombine") {
            run_recombine(p, base_dag, elite_progs, params, rng, res, record_candidate, is_stopped);
        } else if (params.strategy == "core_holdout") {
            run_core_holdout(p, base_dag, params, rng, res, record_candidate, is_stopped);
        } else if (params.strategy == "sa_walk") {
            run_sa_walk(p, base_dag, params, rng, res, record_candidate, is_stopped);
        } else if (params.strategy == "register_rescue") {
            run_register_rescue(p, base_dag, elite_progs, params, rng, res, record_candidate, is_stopped);
        } else {
            run_mitm_lns(p, base_dag, params, rng, res, record_candidate, is_stopped);
        }

        res.elapsed_sec = elapsed(t0);
        return res;
    }

private:
    PairTab T1, TO;
    PruneScratch prune_sc;
    std::vector<DagStep> built_scratch;
    std::vector<DagStep> pruned_scratch;

    static double elapsed(std::chrono::steady_clock::time_point t0) {
        return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
    }

    struct WorkGraph {
        int n = 0;
        int ns = 0;
        U64 v[MAX_NODES];
        int a[MAX_NODES];
        int b[MAX_NODES];
        uint8_t op[MAX_NODES];
        uint8_t is_target[MAX_NODES];
        FlatMap vmap;

        WorkGraph() : vmap(11) {}

        void copy_from(const WorkGraph& o) {
            n = o.n;
            ns = o.ns;
            std::memcpy(v, o.v, n * sizeof(U64));
            std::memcpy(a, o.a, n * sizeof(int));
            std::memcpy(b, o.b, n * sizeof(int));
            std::memcpy(op, o.op, n * sizeof(uint8_t));
            std::memcpy(is_target, o.is_target, n * sizeof(uint8_t));
            vmap.clear(); // O(1)!
            for (int i = 0; i < n; ++i) vmap.set(v[i], i);
        }

        void load(const Puzzle& p, const std::vector<DagStep>& dag, const std::vector<U64>* custom_targets = nullptr) {
            vmap.clear();
            ns = (int)p.start.size();
            n = ns;
            for (int i = 0; i < ns; ++i) {
                v[i] = p.start[i];
                a[i] = b[i] = -1;
                op[i] = 0;
                is_target[i] = 0;
                vmap.set(v[i], i);
            }
            for (const auto& s : dag) {
                if (n >= MAX_NODES - 8) break;
                if (vmap.get(s.v) >= 0) continue;
                int ia = vmap.get(s.a), ib = vmap.get(s.b);
                if (ia < 0 || ib < 0) continue;
                v[n] = s.v;
                a[n] = ia;
                b[n] = ib;
                op[n] = s.op;
                is_target[n] = 0;
                vmap.set(s.v, n);
                ++n;
            }
            const auto& tlist = custom_targets ? *custom_targets : p.targets;
            for (U64 t : tlist) {
                int idx = vmap.get(t);
                if (idx >= 0) is_target[idx] = 1;
            }
        }

        std::vector<DagStep> to_dag() const {
            std::vector<DagStep> out;
            out.reserve(n - ns);
            for (int i = ns; i < n; ++i) {
                out.push_back({op[i], v[a[i]], v[b[i]], v[i]});
            }
            return out;
        }
    };
    WorkGraph wg_scratch;

    void build_t1(const WorkGraph& g, U64 limit) {
        int bits = 10;
        size_t need = (size_t)g.n * (size_t)(g.n + 1) * 3 / 2;
        while (((size_t)1 << bits) < need && bits < 20) ++bits;
        T1.reset(bits, false);
        for (int i = 0; i < g.n; ++i) {
            for (int j = 0; j <= i; ++j) {
                T1.add_pair(g.v, i, j, limit);
            }
        }
        TO.reset(std::max(11, bits - 1), true);
    }

    int find_tab(const PairTab& tb, U64 val, const uint8_t* alw, Rng& rng,
                 int& pa, int& pb, uint8_t& pop, int c) const {
        if (tb.entries.size() <= 1) return c;
        uint32_t h = (uint32_t)((val * 0x9E3779B97F4A7C15ULL) >> (64 - tb.bits)) & tb.mask;
        for (int32_t k = tb.head[h]; k; k = tb.entries[k].next) {
            const auto& e = tb.entries[k];
            if (e.v != val || !alw[e.a] || !alw[e.b]) continue;
            if (rng.randint(++c) == 0) { pa = e.a; pb = e.b; pop = e.op; }
        }
        return c;
    }

    int find_one_step(U64 val, const uint8_t* alw, Rng& rng, int& pa, int& pb, uint8_t& pop) const {
        int c = find_tab(T1, val, alw, rng, pa, pb, pop, 0);
        return find_tab(TO, val, alw, rng, pa, pb, pop, c);
    }

    bool find_two_step(const WorkGraph& wg, U64 target, U64 avoid, U64 limit,
                       const uint8_t* alw, const uint8_t* inr, bool forbid_roots,
                       Rng& rng, int& budget, Recipe& rec) const {
        auto creatable = [&](U64 u) {
            int s = wg.vmap.get(u);
            if (s < 0) return true;
            if (alw[s] || inr[s] == 3) return false;
            if (forbid_roots && inr[s] == 2 && !wg.is_target[s]) return false;
            return true;
        };
        int n = wg.n;
        int st = rng.randint(n);
        int a = 0, b = 0;
        uint8_t op = 0;
        InvOp iv[6];
        for (int k = 0; k < n; ++k) {
            int x = st + k;
            if (x >= n) x -= n;
            if (!alw[x]) continue;
            int m = get_inverses(target, wg.v[x], limit, iv);
            budget -= m;
            for (int j = 0; j < m; ++j) {
                U64 u = iv[j].u;
                if (u == target || u == avoid) continue;
                if (!creatable(u)) continue;
                if (find_one_step(u, alw, rng, a, b, op)) {
                    rec.len = 2;
                    rec.s[0] = {u, a, b, op};
                    rec.s[1] = iv[j].uf ? RStep{target, -1, x, iv[j].op} : RStep{target, x, -1, iv[j].op};
                    return true;
                }
            }
            if (budget <= 0) return false;
        }
        if ((target & 1) == 0) {
            U64 h = target >> 1;
            if (h != avoid && h != target && creatable(h) && find_one_step(h, alw, rng, a, b, op)) {
                rec.len = 2;
                rec.s[0] = {h, a, b, op};
                rec.s[1] = {target, -1, -1, OP_ADD};
                return true;
            }
        }
        U64 q = isqrt_u64(target);
        if (q > 1 && q * q == target && q != avoid && creatable(q) && find_one_step(q, alw, rng, a, b, op)) {
            rec.len = 2;
            rec.s[0] = {q, a, b, op};
            rec.s[1] = {target, -1, -1, OP_MUL};
            return true;
        }
        return false;
    }

    // Exact 3-step Chained Bridge (lvl3a): target = u2 op x, where u2 is 2-step from available
    bool find_three_step_chain(const WorkGraph& wg, U64 target, U64 avoid, U64 limit,
                               const uint8_t* alw, const uint8_t* inr, bool forbid_roots,
                               Rng& rng, int& budget, Recipe& rec) const {
        auto creatable = [&](U64 u) {
            int s = wg.vmap.get(u);
            if (s < 0) return true;
            if (alw[s] || inr[s] == 3) return false;
            if (forbid_roots && inr[s] == 2 && !wg.is_target[s]) return false;
            return true;
        };
        int n = wg.n;
        int st = rng.randint(n);
        int tries = std::min(n, 40);
        InvOp iv[6];
        for (int k = 0; k < tries; ++k) {
            int x = st + k;
            if (x >= n) x -= n;
            if (!alw[x]) continue;
            int m = get_inverses(target, wg.v[x], limit, iv);
            budget -= m;
            for (int j = 0; j < m; ++j) {
                U64 u2 = iv[j].u;
                if (u2 == target || u2 == avoid || !creatable(u2)) continue;
                Recipe sub;
                int sub_b = std::min(budget, 42000);
                if (find_two_step(wg, u2, target, limit, alw, inr, forbid_roots, rng, sub_b, sub)) {
                    rec.len = 3;
                    rec.s[0] = sub.s[0];
                    rec.s[1] = sub.s[1];
                    rec.s[2] = iv[j].uf ? RStep{target, -2, x, iv[j].op}
                                        : RStep{target, x, -2, iv[j].op};
                    return true;
                }
                budget -= (42000 - std::max(0, sub_b));
                if (budget <= 0) return false;
            }
            if (budget <= 0) return false;
        }
        return false;
    }

    // Exact 3-step Meet-in-the-Middle (lvl3b): target = u1 op u2 with both u1, u2 1-step from available
    bool find_three_step_mitm(const WorkGraph& wg, U64 target, U64 avoid, U64 limit,
                              const uint8_t* alw, const uint8_t* inr, bool forbid_roots,
                              Rng& rng, int& budget, Recipe& rec) const {
        auto creatable = [&](U64 u) {
            int s = wg.vmap.get(u);
            if (s < 0) return true;
            if (alw[s] || inr[s] == 3) return false;
            if (forbid_roots && inr[s] == 2 && !wg.is_target[s]) return false;
            return true;
        };
        const PairTab* tabs[2] = {&T1, &TO};
        int t0 = rng.randint(2);
        int a2 = 0, b2 = 0;
        uint8_t op2 = 0;
        InvOp iv[6];
        for (int tt = 0; tt < 2; ++tt) {
            const PairTab* tb = tabs[(t0 + tt) & 1];
            int cnt = (int)tb->entries.size() - 1;
            if (cnt <= 0) continue;
            int st = rng.randint(cnt);
            for (int kk = 0; kk < cnt; ++kk) {
                int k = st + kk;
                if (k >= cnt) k -= cnt;
                const auto& e = tb->entries[k + 1];
                if (!alw[e.a] || !alw[e.b]) continue;
                U64 u1 = e.v;
                if (u1 == target || u1 == avoid || !creatable(u1)) continue;
                int m = get_inverses(target, u1, limit, iv);
                budget -= (m + 1);
                for (int j = 0; j < m; ++j) {
                    U64 u2 = iv[j].u;
                    if (u2 == target || u2 == avoid || u2 == u1 || !creatable(u2)) continue;
                    if (find_one_step(u2, alw, rng, a2, b2, op2)) {
                        rec.len = 3;
                        rec.s[0] = {u1, (int)e.a, (int)e.b, e.op};
                        rec.s[1] = {u2, a2, b2, op2};
                        rec.s[2] = iv[j].uf ? RStep{target, -2, -1, iv[j].op}
                                            : RStep{target, -1, -2, iv[j].op};
                        return true;
                    }
                }
                if (budget <= 0) return false;
            }
        }
        return false;
    }

    // v2.0 Exact 4-Step Meet-in-the-Middle (lvl4, 3 helpers!):
    // target = u1 op u2 where u1 is 1-step from available and u2 is 2-step from available
    bool find_four_step_mitm(const WorkGraph& wg, U64 target, U64 avoid, U64 limit,
                             const uint8_t* alw, const uint8_t* inr, bool forbid_roots,
                             Rng& rng, int& budget, Recipe& rec) const {
        auto creatable = [&](U64 u) {
            int s = wg.vmap.get(u);
            if (s < 0) return true;
            if (alw[s] || inr[s] == 3) return false;
            if (forbid_roots && inr[s] == 2 && !wg.is_target[s]) return false;
            return true;
        };
        const PairTab* tb = &T1;
        int cnt = (int)tb->entries.size() - 1;
        if (cnt <= 0) return false;
        int st = rng.randint(cnt);
        int tries = std::min(cnt, 96);
        InvOp iv[6];
        for (int kk = 0; kk < tries && budget > 0; ++kk) {
            int k = st + kk;
            if (k >= cnt) k -= cnt;
            const auto& e = tb->entries[k + 1];
            if (!alw[e.a] || !alw[e.b]) continue;
            U64 u1 = e.v;
            if (u1 == target || u1 == avoid || !creatable(u1)) continue;
            int m = get_inverses(target, u1, limit, iv);
            budget -= (m + 1);
            for (int j = 0; j < m && budget > 0; ++j) {
                U64 u2 = iv[j].u;
                if (u2 == target || u2 == avoid || u2 == u1 || !creatable(u2)) continue;
                Recipe sub;
                int sub_b = std::min(budget, 22000);
                if (find_two_step(wg, u2, u1, limit, alw, inr, forbid_roots, rng, sub_b, sub)) {
                    // sub.s[0] = helper w (slot -1), sub.s[1] = u2 using -1 (slot -2), s[2] = u1 (slot -3), s[3] = target
                    rec.len = 4;
                    rec.s[0] = sub.s[0];
                    rec.s[1] = sub.s[1];
                    rec.s[2] = {u1, (int)e.a, (int)e.b, e.op};
                    rec.s[3] = iv[j].uf ? RStep{target, -2, -3, iv[j].op}
                                        : RStep{target, -3, -2, iv[j].op};
                    return true;
                }
                budget -= (22000 - std::max(0, sub_b));
            }
        }
        return false;
    }

    // Perform a single LNS cone-cut + exact 1/2/3/4-step MITM repair move
    bool lns_move(const Puzzle& p, const WorkGraph& cur, WorkGraph& out_g,
                  int max_allowed_steps, const SolveParams& params, Rng& rng,
                  const std::vector<U64>* custom_targets = nullptr) {
        int n = cur.n, ns = cur.ns;
        if (n <= ns + 2) return false;

        uint8_t inr[MAX_NODES];
        std::memset(inr, 0, n);
        int rc[MAX_NODES];
        std::memset(rc, 0, n * sizeof(int));
        for (int i = ns; i < n; ++i) {
            rc[cur.a[i]]++;
            if (cur.b[i] != cur.a[i]) rc[cur.b[i]]++;
        }

        // Low-fanout root selection (targets or out-degree <= 3)
        int good_roots[MAX_NODES];
        int ngood = 0;
        for (int i = ns; i < n; ++i) {
            if (cur.is_target[i] || rc[i] <= 3) good_roots[ngood++] = i;
        }
        int nroots = (rng.uniform() < 0.38 && ngood >= 2) ? 2 : 1;
        int r1 = (ngood > 0 && rng.uniform() < 0.92) ? good_roots[rng.randint(ngood)] : (ns + rng.randint(n - ns));
        int r2 = -1;
        if (nroots == 2) {
            if (rng.uniform() < 0.55) {
                int cand = (rng.randint(2) == 0) ? cur.a[r1] : cur.b[r1];
                if (cand >= ns && cand != r1 && rc[cand] <= 4) r2 = cand;
            }
            if (r2 < 0 && ngood >= 2) {
                r2 = good_roots[rng.randint(ngood)];
                if (r2 == r1) r2 = -1;
            }
        }

        int target_cut = 3 + rng.randint(10);
        if (rng.uniform() < 0.14) target_cut = 10 + rng.randint(14);

        inr[r1] = 2;
        if (r2 >= 0) inr[r2] = 2;

        int cut_cnt = (r2 >= 0) ? 2 : 1;
        int q[MAX_NODES];
        int qtop = 0;
        q[qtop++] = r1;
        if (r2 >= 0) q[qtop++] = r2;
        while (qtop > 0 && cut_cnt < target_cut) {
            int u = q[--qtop];
            int parents[2] = {cur.a[u], cur.b[u]};
            for (int pi = 0; pi < 2; ++pi) {
                int x = parents[pi];
                if (pi == 1 && x == parents[0]) continue;
                if (x < ns || inr[x]) continue;
                if (--rc[x] == 0 && !cur.is_target[x]) {
                    inr[x] = 1;
                    ++cut_cnt;
                    q[qtop++] = x;
                    if (cut_cnt >= target_cut) break;
                }
            }
        }

        wg_scratch.copy_from(cur);
        WorkGraph& wg = wg_scratch;
        uint8_t alw[MAX_NODES];
        uint8_t need[MAX_NODES];
        std::memset(alw, 0, sizeof(alw));
        std::memset(need, 0, sizeof(need));
        for (int i = 0; i < ns; ++i) alw[i] = 1;
        for (int i = ns; i < n; ++i) {
            if (!inr[i] || cur.is_target[i]) need[i] = 1;
        }
        bool forbid_roots = (rng.uniform() < params.p_forbid);
        TO.reset(TO.bits, true);

        int emitted = 0;
        int limit_steps = max_allowed_steps;
        built_scratch.clear();
        std::vector<DagStep>& built = built_scratch;

        auto add_avail = [&](U64 val, int a_slot, int b_slot, uint8_t op_code) -> int {
            int slot = wg.vmap.get(val);
            if (slot >= 0) {
                if (alw[slot]) return slot;
                alw[slot] = 1;
                wg.a[slot] = a_slot;
                wg.b[slot] = b_slot;
                wg.op[slot] = op_code;
                built.push_back({op_code, wg.v[a_slot], wg.v[b_slot], val});
                ++emitted;
                return slot;
            }
            if (wg.n >= MAX_NODES - 4) return -1;
            slot = wg.n++;
            wg.v[slot] = val;
            wg.a[slot] = a_slot;
            wg.b[slot] = b_slot;
            wg.op[slot] = op_code;
            wg.is_target[slot] = 0;
            wg.vmap.set(val, slot);
            alw[slot] = 1;
            inr[slot] = 0;
            for (int j = 0; j < wg.n; ++j) {
                if (alw[j]) TO.add_pair(wg.v, slot, j, p.limit);
            }
            built.push_back({op_code, wg.v[a_slot], wg.v[b_slot], val});
            ++emitted;
            return slot;
        };

        // Fast pass 0: immediately mark all surviving nodes whose original operands are both available
        for (int i = ns; i < n; ++i) {
            if (need[i] && !alw[i] && alw[cur.a[i]] && alw[cur.b[i]]) {
                if (emitted >= limit_steps) return false;
                add_avail(wg.v[i], cur.a[i], cur.b[i], cur.op[i]);
            }
        }

        while (true) {
            bool progress = true;
            while (progress) {
                progress = false;
                for (int i = ns; i < n; ++i) {
                    if (!need[i] || alw[i]) continue;
                    int a = 0, b = 0;
                    uint8_t op = 0;
                    if (alw[cur.a[i]] && alw[cur.b[i]] && rng.uniform() < 0.72) {
                        if (emitted >= limit_steps) return false;
                        add_avail(wg.v[i], cur.a[i], cur.b[i], cur.op[i]);
                        progress = true;
                    } else if (find_one_step(wg.v[i], alw, rng, a, b, op)) {
                        if (emitted >= limit_steps) return false;
                        add_avail(wg.v[i], a, b, op);
                        progress = true;
                    }
                }
            }
            int stall = -1;
            for (int i = ns; i < n; ++i) {
                if (need[i] && !alw[i]) { stall = i; break; }
            }
            if (stall < 0) break;

            Recipe rec;
            int budget = 180000;
            bool bridged = find_two_step(wg, wg.v[stall], 0, p.limit, alw, inr, forbid_roots, rng, budget, rec);
            if (!bridged && rng.uniform() < params.p_deep) {
                int deep_b = 420000;
                if (rng.randint(2) == 0) {
                    bridged = find_three_step_mitm(wg, wg.v[stall], 0, p.limit, alw, inr, forbid_roots, rng, deep_b, rec);
                    if (!bridged && deep_b > 0)
                        bridged = find_three_step_chain(wg, wg.v[stall], 0, p.limit, alw, inr, forbid_roots, rng, deep_b, rec);
                } else {
                    bridged = find_three_step_chain(wg, wg.v[stall], 0, p.limit, alw, inr, forbid_roots, rng, deep_b, rec);
                    if (!bridged && deep_b > 0)
                        bridged = find_three_step_mitm(wg, wg.v[stall], 0, p.limit, alw, inr, forbid_roots, rng, deep_b, rec);
                }
            }
            // v2.0 Exact 4-step MITM when cut removed >= 5 nodes!
            if (!bridged && cut_cnt >= 5 && emitted + 4 <= limit_steps && rng.uniform() < params.p_deep4) {
                int b4 = 240000;
                bridged = find_four_step_mitm(wg, wg.v[stall], 0, p.limit, alw, inr, forbid_roots, rng, b4, rec);
            }
            if (!bridged || emitted + rec.len > limit_steps) return false;

            int new_slots[4];
            for (int k = 0; k < rec.len; ++k) {
                int sa = (rec.s[k].a < 0) ? new_slots[-1 - rec.s[k].a] : rec.s[k].a;
                int sb = (rec.s[k].b < 0) ? new_slots[-1 - rec.s[k].b] : rec.s[k].b;
                new_slots[k] = add_avail(rec.s[k].v, sa, sb, rec.s[k].op);
                if (new_slots[k] < 0) return false;
            }
        }

        if (!prune_dag_fast(p, built, pruned_scratch, prune_sc, custom_targets)) return false;
        if ((int)pruned_scratch.size() > max_allowed_steps) return false;
        out_g.load(p, pruned_scratch, custom_targets);
        return true;
    }

    // Strategy 1: Multi-Scale MITM-LNS with Plateau Walk
    template <typename RecFn, typename StopFn>
    void run_mitm_lns(const Puzzle& p, const std::vector<DagStep>& base_dag,
                      const SolveParams& params, Rng& rng, SolveResult& res,
                      RecFn& record_candidate, StopFn& is_stopped) {
        WorkGraph cur, best_wg, cand;
        cur.load(p, base_dag);
        best_wg.copy_from(cur);
        build_t1(cur, p.limit);
        int stall = 0;
        int best_dag_len = (int)base_dag.size();

        while (!is_stopped()) {
            res.moves_evaluated++;
            int cur_len = cur.n - cur.ns;
            int max_steps = std::min(best_dag_len + params.slack, cur_len + 1);
            if (lns_move(p, cur, cand, max_steps, params, rng)) {
                int clen = cand.n - cand.ns;
                bool accept = (clen <= cur_len) ||
                              (clen <= best_dag_len + params.slack && rng.uniform() < params.p_up);
                if (accept) {
                    auto dag = cand.to_dag();
                    if (clen <= res.best_len) {
                        if (record_candidate(dag, true)) {
                            best_dag_len = res.best_len;
                            best_wg.copy_from(cand);
                            stall = 0;
                        }
                    }
                    cur.copy_from(cand);
                    build_t1(cur, p.limit);
                    if (clen < best_dag_len) { best_dag_len = clen; best_wg.copy_from(cand); stall = 0; }
                }
            }
            if (++stall > 4000) {
                cur.copy_from(best_wg);
                build_t1(cur, p.limit);
                stall = 0;
            }
        }
    }

    // Compute exclusive cone size for each non-start target (for Cone-Weighted Holdout!)
    std::vector<int> target_cone_weights(const Puzzle& p, const std::vector<DagStep>& dag,
                                         const std::vector<U64>& targets) {
        std::vector<int> w(targets.size(), 1);
        WorkGraph wg;
        wg.load(p, dag);
        int rc[MAX_NODES];
        std::memset(rc, 0, wg.n * sizeof(int));
        for (int i = wg.ns; i < wg.n; ++i) {
            rc[wg.a[i]]++;
            if (wg.b[i] != wg.a[i]) rc[wg.b[i]]++;
        }
        for (size_t ti = 0; ti < targets.size(); ++ti) {
            int root = wg.vmap.get(targets[ti]);
            if (root < wg.ns) continue;
            int trc[MAX_NODES];
            std::memcpy(trc, rc, wg.n * sizeof(int));
            uint8_t vis[MAX_NODES];
            std::memset(vis, 0, wg.n);
            int q[MAX_NODES], qt = 0, cnt = 1;
            vis[root] = 1;
            q[qt++] = root;
            while (qt > 0) {
                int u = q[--qt];
                int ps[2] = {wg.a[u], wg.b[u]};
                for (int pi = 0; pi < 2; ++pi) {
                    int x = ps[pi];
                    if (pi == 1 && x == ps[0]) continue;
                    if (x < wg.ns || vis[x]) continue;
                    if (--trc[x] == 0 && !wg.is_target[x]) {
                        vis[x] = 1;
                        ++cnt;
                        q[qt++] = x;
                    }
                }
            }
            w[ti] = std::max(1, cnt * cnt);
        }
        return w;
    }

    // Strategy 2 (v2.0): Cone-Weighted Core-Holdout + Shared-Helper Multi-Target Synthesis!
    template <typename RecFn, typename StopFn>
    void run_core_holdout(const Puzzle& p, const std::vector<DagStep>& base_dag,
                          const SolveParams& params, Rng& rng, SolveResult& res,
                          RecFn& record_candidate, StopFn& is_stopped) {
        int K = std::max(1, std::min(4, params.holdout_k));
        std::vector<U64> non_start_targets;
        for (U64 t : p.targets) {
            if (std::find(p.start.begin(), p.start.end(), t) == p.start.end()) {
                non_start_targets.push_back(t);
            }
        }
        if ((int)non_start_targets.size() <= K + 2) {
            run_mitm_lns(p, base_dag, params, rng, res, record_candidate, is_stopped);
            return;
        }

        std::vector<DagStep> current_full = base_dag;
        FlatMap shared_map(12);
        struct SharedRec { int x; uint8_t op; uint8_t uf; };
        std::vector<SharedRec> shared_info;
        shared_info.reserve(2048);

        while (!is_stopped()) {
            // 70% Cone-Weighted target selection, 30% uniform random
            std::vector<U64> held, kept;
            held.reserve(K);
            kept.reserve(non_start_targets.size());
            std::vector<uint8_t> picked(non_start_targets.size(), 0);

            if (rng.uniform() < 0.70) {
                auto cw = target_cone_weights(p, current_full, non_start_targets);
                for (int c = 0; c < K; ++c) {
                    int tot = 0;
                    for (size_t i = 0; i < cw.size(); ++i) if (!picked[i]) tot += cw[i];
                    int r = rng.randint(std::max(1, tot));
                    int acc = 0, chosen = 0;
                    for (size_t i = 0; i < cw.size(); ++i) {
                        if (picked[i]) continue;
                        acc += cw[i];
                        if (acc > r) { chosen = (int)i; break; }
                    }
                    picked[chosen] = 1;
                    held.push_back(non_start_targets[chosen]);
                }
            } else {
                for (int c = 0; c < K; ++c) {
                    int idx = rng.randint((int)non_start_targets.size());
                    while (picked[idx]) idx = (idx + 1) % (int)non_start_targets.size();
                    picked[idx] = 1;
                    held.push_back(non_start_targets[idx]);
                }
            }
            for (size_t i = 0; i < non_start_targets.size(); ++i) {
                if (!picked[i]) kept.push_back(non_start_targets[i]);
            }

            std::vector<DagStep> core_dag;
            if (!prune_dag_fast(p, current_full, core_dag, prune_sc, &kept)) continue;
            int orig_core_len = (int)core_dag.size();
            if (orig_core_len < 6) continue;

            WorkGraph core_wg, cand_wg, best_core_wg;
            core_wg.load(p, core_dag, &kept);
            best_core_wg.copy_from(core_wg);
            build_t1(core_wg, p.limit);
            int best_core = orig_core_len;

            SolveParams core_p = params;
            core_p.p_deep = 0.35;
            core_p.p_deep4 = 0.05;
            core_p.p_up = 0.04;
            int core_iters = 420;
            for (int it = 0; it < core_iters && !is_stopped(); ++it) {
                res.moves_evaluated++;
                int clen = core_wg.n - core_wg.ns;
                if (lns_move(p, core_wg, cand_wg, std::min(orig_core_len + 1, clen + 1), core_p, rng, &kept)) {
                    int nlen = cand_wg.n - cand_wg.ns;
                    if (nlen <= clen || rng.uniform() < 0.04) {
                        core_wg.copy_from(cand_wg);
                        build_t1(core_wg, p.limit);
                        if (nlen <= best_core) {
                            best_core = nlen;
                            best_core_wg.copy_from(cand_wg);
                        }
                    }
                }
            }

            // Rebuild K held-out targets with Shared-Helper Pair Synthesis + 1/2/3/4-step MITM!
            auto try_rebuild = [&](const WorkGraph& seed_core) {
                WorkGraph wg;
                wg.copy_from(seed_core);
                build_t1(wg, p.limit);
                uint8_t alw[MAX_NODES], inr[MAX_NODES];
                std::memset(alw, 0, sizeof(alw));
                std::memset(inr, 0, sizeof(inr));
                for (int i = 0; i < wg.n; ++i) alw[i] = 1;
                std::vector<DagStep> built = wg.to_dag();

                for (int ord = 0; ord < 3 && !is_stopped(); ++ord) {
                    WorkGraph w2;
                    w2.copy_from(wg);
                    std::vector<DagStep> b2 = built;
                    uint8_t a2[MAX_NODES];
                    std::memcpy(a2, alw, sizeof(alw));
                    TO.reset(TO.bits, true);

                    auto append_node = [&](U64 val, int sa, int sb, uint8_t op) -> int {
                        int existing = w2.vmap.get(val);
                        if (existing >= 0 && a2[existing]) return existing;
                        if (w2.n >= MAX_NODES - 4) return -1;
                        int slot = w2.n++;
                        w2.v[slot] = val; w2.a[slot] = sa; w2.b[slot] = sb; w2.op[slot] = op;
                        w2.vmap.set(val, slot); a2[slot] = 1;
                        for (int j = 0; j < w2.n; ++j) if (a2[j]) TO.add_pair(w2.v, slot, j, p.limit);
                        b2.push_back({op, w2.v[sa], w2.v[sb], val});
                        return slot;
                    };

                    std::vector<U64> h_ord = held;
                    for (int i = 0; i < K; ++i) std::swap(h_ord[i], h_ord[i + rng.randint(K - i)]);
                    std::vector<uint8_t> done_h(K, 0);

                    // Pass A: Shared-Helper Pair Synthesis (if K >= 2, try building a pair of held targets with ONE shared 1-step helper = 3 steps total!)
                    if (K >= 2) {
                        for (int hi1 = 0; hi1 < K; ++hi1) {
                            if (done_h[hi1]) continue;
                            U64 t1 = h_ord[hi1];
                            if (w2.vmap.get(t1) >= 0 && a2[w2.vmap.get(t1)]) { done_h[hi1] = 1; continue; }
                            shared_map.clear();
                            shared_info.clear();
                            InvOp iv[6];
                            for (int x = 0; x < w2.n; ++x) {
                                if (!a2[x]) continue;
                                int m = get_inverses(t1, w2.v[x], p.limit, iv);
                                for (int j = 0; j < m; ++j) {
                                    if (shared_map.get(iv[j].u) < 0 && (int)shared_info.size() < 2000) {
                                        shared_map.set(iv[j].u, (int32_t)shared_info.size());
                                        shared_info.push_back({x, iv[j].op, iv[j].uf});
                                    }
                                }
                            }
                            bool pair_hit = false;
                            for (int hi2 = hi1 + 1; hi2 < K && !pair_hit; ++hi2) {
                                if (done_h[hi2]) continue;
                                U64 t2 = h_ord[hi2];
                                for (int y = 0; y < w2.n && !pair_hit; ++y) {
                                    if (!a2[y]) continue;
                                    int m = get_inverses(t2, w2.v[y], p.limit, iv);
                                    for (int j = 0; j < m; ++j) {
                                        int si = shared_map.get(iv[j].u);
                                        if (si < 0) continue;
                                        int pa = 0, pb = 0;
                                        uint8_t pop = 0;
                                        if (find_one_step(iv[j].u, a2, rng, pa, pb, pop)) {
                                            if ((int)b2.size() + 3 <= res.best_len) {
                                                int us = append_node(iv[j].u, pa, pb, pop);
                                                if (us >= 0) {
                                                    const auto& r1 = shared_info[si];
                                                    append_node(t1, r1.uf ? us : r1.x, r1.uf ? r1.x : us, r1.op);
                                                    append_node(t2, iv[j].uf ? us : y, iv[j].uf ? y : us, iv[j].op);
                                                    done_h[hi1] = done_h[hi2] = 1;
                                                    pair_hit = true;
                                                }
                                            }
                                            break;
                                        }
                                    }
                                }
                            }
                        }
                    }

                    // Pass B: Build any remaining held targets via 1/2/3/4-step exact MITM
                    bool all_ok = true;
                    for (int hi = 0; hi < K; ++hi) {
                        if (done_h[hi]) continue;
                        U64 ht = h_ord[hi];
                        if (w2.vmap.get(ht) >= 0 && a2[w2.vmap.get(ht)]) continue;
                        int pa = 0, pb = 0;
                        uint8_t pop = 0;
                        if (find_one_step(ht, a2, rng, pa, pb, pop)) {
                            if (append_node(ht, pa, pb, pop) < 0) { all_ok = false; break; }
                            continue;
                        }
                        Recipe rec;
                        int bud = 250000;
                        bool ok = find_two_step(w2, ht, 0, p.limit, a2, inr, false, rng, bud, rec);
                        if (!ok) {
                            int bud3 = 550000;
                            ok = find_three_step_mitm(w2, ht, 0, p.limit, a2, inr, false, rng, bud3, rec);
                            if (!ok && bud3 > 0)
                                ok = find_three_step_chain(w2, ht, 0, p.limit, a2, inr, false, rng, bud3, rec);
                        }
                        if (!ok && (int)b2.size() + 4 <= res.best_len) {
                            int bud4 = 250000;
                            ok = find_four_step_mitm(w2, ht, 0, p.limit, a2, inr, false, rng, bud4, rec);
                        }
                        if (!ok || (int)b2.size() + rec.len > res.best_len) { all_ok = false; break; }
                        int new_slots[4];
                        for (int k = 0; k < rec.len; ++k) {
                            int sa = (rec.s[k].a < 0) ? new_slots[-1 - rec.s[k].a] : rec.s[k].a;
                            int sb = (rec.s[k].b < 0) ? new_slots[-1 - rec.s[k].b] : rec.s[k].b;
                            new_slots[k] = append_node(rec.s[k].v, sa, sb, rec.s[k].op);
                            if (new_slots[k] < 0) { all_ok = false; break; }
                        }
                        if (!all_ok) break;
                    }
                    if (all_ok) {
                        if (prune_dag_fast(p, b2, pruned_scratch, prune_sc) && (int)pruned_scratch.size() <= res.best_len) {
                            if (record_candidate(pruned_scratch, true)) {
                                current_full = pruned_scratch;
                            } else if ((int)pruned_scratch.size() == res.best_len && rng.uniform() < 0.35) {
                                current_full = pruned_scratch;
                            }
                        }
                    }
                }
            };

            try_rebuild(best_core_wg);
            if (best_core_wg.n != core_wg.n) try_rebuild(core_wg);
        }
    }

    // Strategy 3: High-Throughput Simulated Annealing with Cooling, Reheat & Recipe Diversification
    template <typename RecFn, typename StopFn>
    void run_sa_walk(const Puzzle& p, const std::vector<DagStep>& base_dag,
                     const SolveParams& params, Rng& rng, SolveResult& res,
                     RecFn& record_candidate, StopFn& is_stopped) {
        WorkGraph cur, best_wg, cand;
        cur.load(p, base_dag);
        best_wg.copy_from(cur);
        build_t1(cur, p.limit);
        int best_len = (int)base_dag.size();
        double T_init = std::max(0.15, params.sa_temp);
        double T_min = 0.03;
        double T = T_init;
        int since_best = 0;

        SolveParams sa_p = params;
        sa_p.p_deep = 0.25;

        while (!is_stopped()) {
            res.moves_evaluated++;
            int cur_len = cur.n - cur.ns;

            if (rng.uniform() < 0.22) {
                uint8_t alw[MAX_NODES];
                std::memset(alw, 0, cur.n);
                int pick = cur.ns + rng.randint(cur.n - cur.ns);
                for (int i = 0; i < pick; ++i) alw[i] = 1;
                int pa = 0, pb = 0;
                uint8_t pop = 0;
                if (find_one_step(cur.v[pick], alw, rng, pa, pb, pop)) {
                    if (pop != cur.op[pick] || pa != cur.a[pick] || pb != cur.b[pick]) {
                        wg_scratch.copy_from(cur);
                        wg_scratch.a[pick] = pa; wg_scratch.b[pick] = pb; wg_scratch.op[pick] = pop;
                        if (prune_dag_fast(p, wg_scratch.to_dag(), pruned_scratch, prune_sc)) {
                            int nlen = (int)pruned_scratch.size();
                            if (nlen <= res.best_len) {
                                if (record_candidate(pruned_scratch, true)) {
                                    best_len = res.best_len;
                                    best_wg.load(p, pruned_scratch);
                                    since_best = 0;
                                }
                            }
                            if (nlen <= cur_len) {
                                cur.load(p, pruned_scratch);
                                build_t1(cur, p.limit);
                                continue;
                            }
                        }
                    }
                }
            }

            int max_steps = std::min(best_len + 3, cur_len + 2);
            if (lns_move(p, cur, cand, max_steps, sa_p, rng)) {
                int nlen = cand.n - cand.ns;
                int delta = nlen - cur_len;
                bool accept = (delta <= 0) || (rng.uniform() < std::exp(-(double)delta / T));
                if (accept) {
                    auto dag = cand.to_dag();
                    if (nlen <= res.best_len) {
                        if (record_candidate(dag, true)) {
                            best_len = res.best_len;
                            best_wg.copy_from(cand);
                            since_best = 0;
                        }
                    }
                    cur.copy_from(cand);
                    build_t1(cur, p.limit);
                    if (nlen < best_len) { best_len = nlen; best_wg.copy_from(cand); since_best = 0; }
                }
            }

            T *= 0.9996;
            if (T < T_min) T = T_init * (0.6 + 0.6 * rng.uniform());
            if (++since_best > 6000) {
                cur.copy_from(best_wg);
                build_t1(cur, p.limit);
                T = T_init;
                since_best = 0;
            }
        }
    }

    // Strategy 4 (v2.0): Exact Single-Cut & Pair-Cut Algebraic Cone Closure + Multi-Parent Crossover!
    template <typename RecFn, typename StopFn>
    void run_recombine(const Puzzle& p, const std::vector<DagStep>& base_dag,
                       const std::vector<std::vector<Instr>>& elite_progs,
                       const SolveParams& params, Rng& rng, SolveResult& res,
                       RecFn& record_candidate, StopFn& is_stopped) {
        std::vector<std::vector<DagStep>> parents;
        parents.push_back(base_dag);
        for (const auto& ep : elite_progs) {
            if (!verify_program(p, ep)) continue;
            auto d = decode_program(p, ep);
            std::vector<DagStep> pr;
            if (prune_dag_fast(p, d, pr, prune_sc)) parents.push_back(std::move(pr));
        }

        if (parents.size() < 4) {
            WorkGraph cur, cand;
            cur.load(p, base_dag);
            build_t1(cur, p.limit);
            std::vector<U64> seen_h = {dag_value_hash(base_dag)};
            for (int it = 0; it < 900 && parents.size() < 6 && !is_stopped(); ++it) {
                res.moves_evaluated++;
                if (lns_move(p, cur, cand, (int)base_dag.size(), params, rng)) {
                    auto d = cand.to_dag();
                    if ((int)d.size() <= res.best_len) record_candidate(d, true);
                    U64 h = dag_value_hash(d);
                    if ((int)d.size() <= (int)base_dag.size() &&
                        std::find(seen_h.begin(), seen_h.end(), h) == seen_h.end()) {
                        seen_h.push_back(h);
                        parents.push_back(d);
                        cur.copy_from(cand);
                        build_t1(cur, p.limit);
                    }
                }
            }
        }

        // Build complete algebraic recipe hypergraph over all parent values
        FlatMap val2idx(12);
        std::vector<U64> all_vals;
        std::vector<std::vector<DagStep>> recipes_for;
        auto add_val = [&](U64 v) -> int {
            int idx = val2idx.get(v);
            if (idx >= 0) return idx;
            idx = (int)all_vals.size();
            all_vals.push_back(v);
            recipes_for.emplace_back();
            val2idx.set(v, idx);
            return idx;
        };
        for (U64 s : p.start) add_val(s);
        for (const auto& par : parents) {
            for (const auto& st : par) {
                int idx = add_val(st.v);
                add_val(st.a);
                add_val(st.b);
                bool dup = false;
                for (const auto& ex : recipes_for[idx]) {
                    if (ex.op == st.op && ((ex.a == st.a && ex.b == st.b) ||
                        ((st.op == OP_ADD || st.op == OP_MUL) && ex.a == st.b && ex.b == st.a))) {
                        dup = true; break;
                    }
                }
                if (!dup) recipes_for[idx].push_back(st);
            }
        }

        int nv = (int)all_vals.size();
        int cap_nv = std::min(nv, 950);
        for (int i = 0; i < cap_nv && !is_stopped(); ++i) {
            U64 x = all_vals[i];
            for (int j = 0; j <= i; ++j) {
                U64 y = all_vals[j];
                U64 hi = std::max(x, y), lo = std::min(x, y);
                auto try_add = [&](uint8_t op, U64 a, U64 b, U64 z) {
                    int zi = val2idx.get(z);
                    if (zi < (int)p.start.size()) return;
                    if (recipes_for[zi].size() >= 20) return;
                    for (const auto& ex : recipes_for[zi]) {
                        if (ex.op == op && ((ex.a == a && ex.b == b) ||
                            ((op == OP_ADD || op == OP_MUL) && ex.a == b && ex.b == a))) return;
                    }
                    recipes_for[zi].push_back({op, a, b, z});
                };
                if ((U128)hi + lo <= p.limit) try_add(OP_ADD, hi, lo, hi + lo);
                if (hi > lo) try_add(OP_SUB, hi, lo, hi - lo);
                if (lo > 1) {
                    if ((U128)hi * lo <= p.limit) try_add(OP_MUL, hi, lo, (U64)((U128)hi * lo));
                    if (hi % lo == 0) try_add(OP_DIV, hi, lo, hi / lo);
                }
            }
        }

        // Phase 1 (v2.0): Exact Single-Cut Cone Closure across every parent!
        int ns = (int)p.start.size();
        for (size_t pi = 0; pi < parents.size() && !is_stopped(); ++pi) {
            WorkGraph wg;
            wg.load(p, parents[pi]);
            int n = wg.n;
            // Compute exact blocked set (descendants) and exclusive cone size for each node i
            int rc[MAX_NODES];
            std::memset(rc, 0, n * sizeof(int));
            for (int i = ns; i < n; ++i) {
                rc[wg.a[i]]++;
                if (wg.b[i] != wg.a[i]) rc[wg.b[i]]++;
            }
            for (int i = ns; i < n && !is_stopped(); ++i) {
                res.moves_evaluated++;
                // Find exclusive cone size of node i
                int trc[MAX_NODES];
                std::memcpy(trc, rc, n * sizeof(int));
                uint8_t in_cone[MAX_NODES];
                std::memset(in_cone, 0, n);
                in_cone[i] = 1;
                int q[MAX_NODES], qt = 0, cone_sz = 1;
                q[qt++] = i;
                while (qt > 0) {
                    int u = q[--qt];
                    int ps[2] = {wg.a[u], wg.b[u]};
                    for (int k = 0; k < 2; ++k) {
                        int x = ps[k];
                        if (k == 1 && x == ps[0]) continue;
                        if (x < ns || in_cone[x]) continue;
                        if (--trc[x] == 0 && !wg.is_target[x]) {
                            in_cone[x] = 1;
                            ++cone_sz;
                            q[qt++] = x;
                        }
                    }
                }
                if (cone_sz < 2) continue;
                // Mark blocked nodes (in_cone OR depends on i)
                uint8_t blocked[MAX_NODES];
                std::memcpy(blocked, in_cone, n);
                for (int j = i + 1; j < n; ++j) {
                    if (blocked[wg.a[j]] || blocked[wg.b[j]]) blocked[j] = 1;
                }
                // Check all cross-parent recipes for wg.v[i]:
                // 1-step replacement: both inputs already in wg and NOT blocked -> strictly saves >= (cone_sz - 1) >= 1 step!
                int vi = val2idx.get(wg.v[i]);
                if (vi < ns) continue;
                for (const auto& r : recipes_for[vi]) {
                    int ia = wg.vmap.get(r.a), ib = wg.vmap.get(r.b);
                    bool a_free = (ia >= 0 && !blocked[ia]);
                    bool b_free = (ib >= 0 && !blocked[ib]);
                    if (a_free && b_free) {
                        auto mixed = parents[pi];
                        mixed[i - ns] = r;
                        if (prune_dag_fast(p, mixed, pruned_scratch, prune_sc) && (int)pruned_scratch.size() < res.best_len) {
                            if (record_candidate(pruned_scratch, true)) parents.push_back(pruned_scratch);
                        }
                    } else if (cone_sz >= 3 && (a_free ^ b_free)) {
                        // 2-step replacement: one operand free, other operand 1-step from free nodes!
                        U64 miss = a_free ? r.b : r.a;
                        int mi = val2idx.get(miss);
                        if (mi >= ns) {
                            for (const auto& r2 : recipes_for[mi]) {
                                int i2a = wg.vmap.get(r2.a), i2b = wg.vmap.get(r2.b);
                                if (i2a >= 0 && !blocked[i2a] && i2b >= 0 && !blocked[i2b]) {
                                    auto mixed = parents[pi];
                                    mixed[i - ns] = r;
                                    mixed.push_back(r2);
                                    if (prune_dag_fast(p, mixed, pruned_scratch, prune_sc) && (int)pruned_scratch.size() < res.best_len) {
                                        if (record_candidate(pruned_scratch, true)) parents.push_back(pruned_scratch);
                                    }
                                    break;
                                }
                            }
                        }
                    }
                }
            }
        }

        // Phase 2: High-Speed Randomized Multi-Parent Hypergraph Crossover (200k+ moves/sec!)
        while (!is_stopped()) {
            res.moves_evaluated++;
            const auto& base = parents[rng.randint((int)parents.size())];
            built_scratch = base;
            int flips = 1 + rng.randint(5);
            for (int f = 0; f < flips; ++f) {
                int pos = rng.randint((int)built_scratch.size());
                int vi = val2idx.get(built_scratch[pos].v);
                if (vi >= ns && recipes_for[vi].size() >= 2) {
                    const auto& alt = recipes_for[vi][rng.randint((int)recipes_for[vi].size())];
                    built_scratch[pos] = alt;
                    auto ensure_def = [&](U64 need_v) {
                        int nvi = val2idx.get(need_v);
                        if (nvi < ns) return;
                        for (const auto& s : built_scratch) if (s.v == need_v) return;
                        if (!recipes_for[nvi].empty()) {
                            built_scratch.push_back(recipes_for[nvi][rng.randint((int)recipes_for[nvi].size())]);
                        }
                    };
                    ensure_def(alt.a);
                    ensure_def(alt.b);
                }
            }
            if (prune_dag_fast(p, built_scratch, pruned_scratch, prune_sc)) {
                if ((int)pruned_scratch.size() <= res.best_len) {
                    if (record_candidate(pruned_scratch, true)) {
                        parents.push_back(pruned_scratch);
                    } else if ((int)pruned_scratch.size() == res.best_len && parents.size() < 28) {
                        parents.push_back(pruned_scratch);
                    }
                }
            }
        }
    }

    // Strategy 5 (v2.0): Register-Pressure-Guided Rescue (Peak-window recipe swaps + Bidirectional BnB!)
    template <typename RecFn, typename StopFn>
    void run_register_rescue(const Puzzle& p, const std::vector<DagStep>& base_dag,
                             const std::vector<std::vector<Instr>>& elite_progs,
                             const SolveParams& params, Rng& rng, SolveResult& res,
                             RecFn& record_candidate, StopFn& is_stopped) {
        std::vector<std::vector<DagStep>> pool;
        pool.push_back(base_dag);
        for (const auto& ep : elite_progs) {
            if (!verify_program(p, ep)) continue;
            auto d = decode_program(p, ep);
            std::vector<DagStep> pr;
            if (prune_dag_fast(p, d, pr, prune_sc)) pool.push_back(std::move(pr));
        }

        WorkGraph cur, cand;
        cur.load(p, pool[rng.randint((int)pool.size())]);
        build_t1(cur, p.limit);
        SolveParams rp = params;
        rp.p_deep = 0.38;
        rp.p_deep4 = 0.05;
        rp.slack = 1;
        int iter = 0;

        while (!is_stopped()) {
            res.moves_evaluated++;
            if (++iter % 1500 == 0 && !pool.empty()) {
                cur.load(p, pool[rng.randint((int)pool.size())]);
                build_t1(cur, p.limit);
            }
            int cur_len = cur.n - cur.ns;
            if (lns_move(p, cur, cand, std::min(res.best_len, cur_len + 1), rp, rng)) {
                auto dag = cand.to_dag();
                int clen = (int)dag.size();
                if (clen < res.best_len) {
                    if (record_candidate(dag, true)) {
                        pool.push_back(dag);
                        cur.copy_from(cand);
                        build_t1(cur, p.limit);
                        continue;
                    }
                    std::vector<int> prof;
                    int pk = live_profile(p, dag, prof);
                    if (pk == p.registers + 1 || pk == p.registers + 2) {
                        WorkGraph sg;
                        sg.load(p, dag);
                        build_t1(sg, p.limit);
                        for (int sw = 0; sw < 32 && !is_stopped(); ++sw) {
                            int pos = sg.ns + rng.randint(sg.n - sg.ns);
                            uint8_t alw[MAX_NODES];
                            std::memset(alw, 0, sg.n);
                            for (int i = 0; i < pos; ++i) alw[i] = 1;
                            int pa = 0, pb = 0;
                            uint8_t pop = 0;
                            if (find_one_step(sg.v[pos], alw, rng, pa, pb, pop)) {
                                wg_scratch.copy_from(sg);
                                wg_scratch.a[pos] = pa; wg_scratch.b[pos] = pb; wg_scratch.op[pos] = pop;
                                if (prune_dag_fast(p, wg_scratch.to_dag(), pruned_scratch, prune_sc) &&
                                    (int)pruned_scratch.size() < res.best_len) {
                                    if (record_candidate(pruned_scratch, true)) {
                                        pool.push_back(pruned_scratch);
                                        cur.load(p, pruned_scratch);
                                        build_t1(cur, p.limit);
                                        break;
                                    }
                                }
                            }
                        }
                    }
                } else if (clen == res.best_len) {
                    record_candidate(dag, false);
                    cur.copy_from(cand);
                    build_t1(cur, p.limit);
                }
            }
        }
    }
};

} // namespace elf
