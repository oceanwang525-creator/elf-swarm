#pragma once
/*
 * mini_json.hpp - Zero-dependency JSON parser/serializer preserving EXACT uint64/int64 integers
 * (crucial for Elf Calculator values up to 1e18 which exceed IEEE-754 double 53-bit precision).
 */

#include <cctype>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <map>
#include <sstream>
#include <string>
#include <vector>

namespace mjson {

struct Value {
    enum Type { NUL, BOOL, UINT, INT, DOUBLE, STR, ARR, OBJ } type = NUL;
    bool b = false;
    uint64_t u = 0;
    int64_t i = 0;
    double d = 0.0;
    std::string s;
    std::vector<Value> arr;
    std::map<std::string, Value> obj;

    static Value make_null() { return Value{}; }
    static Value make_bool(bool v) { Value x; x.type = BOOL; x.b = v; return x; }
    static Value make_uint(uint64_t v) { Value x; x.type = UINT; x.u = v; x.i = (int64_t)v; x.d = (double)v; return x; }
    static Value make_int(int64_t v) { Value x; x.type = INT; x.i = v; x.u = (uint64_t)v; x.d = (double)v; return x; }
    static Value make_double(double v) { Value x; x.type = DOUBLE; x.d = v; return x; }
    static Value make_str(std::string v) { Value x; x.type = STR; x.s = std::move(v); return x; }
    static Value make_arr() { Value x; x.type = ARR; return x; }
    static Value make_obj() { Value x; x.type = OBJ; return x; }

    bool has(const std::string& k) const { return type == OBJ && obj.find(k) != obj.end(); }
    const Value& at(const std::string& k) const {
        static const Value empty;
        if (type != OBJ) return empty;
        auto it = obj.find(k);
        return it == obj.end() ? empty : it->second;
    }
    uint64_t as_u64(uint64_t def = 0) const {
        if (type == UINT) return u;
        if (type == INT) return i >= 0 ? (uint64_t)i : def;
        if (type == DOUBLE) return (uint64_t)d;
        return def;
    }
    int64_t as_i64(int64_t def = 0) const {
        if (type == INT) return i;
        if (type == UINT) return (int64_t)u;
        if (type == DOUBLE) return (int64_t)d;
        return def;
    }
    double as_double(double def = 0.0) const {
        if (type == DOUBLE) return d;
        if (type == INT) return (double)i;
        if (type == UINT) return (double)u;
        return def;
    }
    bool as_bool(bool def = false) const { return type == BOOL ? b : def; }
    std::string as_str(const std::string& def = "") const { return type == STR ? s : def; }
};

class Parser {
    const std::string& src;
    size_t pos = 0;

    void skip_ws() {
        while (pos < src.size() && (src[pos] == ' ' || src[pos] == '\t' || src[pos] == '\r' || src[pos] == '\n')) ++pos;
    }

    bool parse_str_raw(std::string& out) {
        if (pos >= src.size() || src[pos] != '"') return false;
        ++pos;
        out.clear();
        while (pos < src.size()) {
            char c = src[pos++];
            if (c == '"') return true;
            if (c == '\\') {
                if (pos >= src.size()) return false;
                char e = src[pos++];
                switch (e) {
                    case '"': out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/': out.push_back('/'); break;
                    case 'b': out.push_back('\b'); break;
                    case 'f': out.push_back('\f'); break;
                    case 'n': out.push_back('\n'); break;
                    case 'r': out.push_back('\r'); break;
                    case 't': out.push_back('\t'); break;
                    case 'u': {
                        if (pos + 4 > src.size()) return false;
                        unsigned cp = 0;
                        for (int k = 0; k < 4; ++k) {
                            char h = src[pos++];
                            cp <<= 4;
                            if (h >= '0' && h <= '9') cp |= (unsigned)(h - '0');
                            else if (h >= 'a' && h <= 'f') cp |= (unsigned)(h - 'a' + 10);
                            else if (h >= 'A' && h <= 'F') cp |= (unsigned)(h - 'A' + 10);
                            else return false;
                        }
                        if (cp < 0x80) out.push_back((char)cp);
                        else if (cp < 0x800) {
                            out.push_back((char)(0xC0 | (cp >> 6)));
                            out.push_back((char)(0x80 | (cp & 0x3F)));
                        } else {
                            out.push_back((char)(0xE0 | (cp >> 12)));
                            out.push_back((char)(0x80 | ((cp >> 6) & 0x3F)));
                            out.push_back((char)(0x80 | (cp & 0x3F)));
                        }
                        break;
                    }
                    default: out.push_back(e); break;
                }
            } else {
                out.push_back(c);
            }
        }
        return false;
    }

public:
    explicit Parser(const std::string& s) : src(s) {}

    bool parse(Value& out) {
        skip_ws();
        if (pos >= src.size()) return false;
        char c = src[pos];
        if (c == 'n' && src.compare(pos, 4, "null") == 0) { pos += 4; out = Value::make_null(); return true; }
        if (c == 't' && src.compare(pos, 4, "true") == 0) { pos += 4; out = Value::make_bool(true); return true; }
        if (c == 'f' && src.compare(pos, 5, "false") == 0) { pos += 5; out = Value::make_bool(false); return true; }
        if (c == '"') {
            std::string s;
            if (!parse_str_raw(s)) return false;
            out = Value::make_str(std::move(s));
            return true;
        }
        if (c == '[') {
            ++pos;
            out = Value::make_arr();
            skip_ws();
            if (pos < src.size() && src[pos] == ']') { ++pos; return true; }
            while (pos < src.size()) {
                Value item;
                if (!parse(item)) return false;
                out.arr.push_back(std::move(item));
                skip_ws();
                if (pos < src.size() && src[pos] == ',') { ++pos; continue; }
                if (pos < src.size() && src[pos] == ']') { ++pos; return true; }
                return false;
            }
            return false;
        }
        if (c == '{') {
            ++pos;
            out = Value::make_obj();
            skip_ws();
            if (pos < src.size() && src[pos] == '}') { ++pos; return true; }
            while (pos < src.size()) {
                skip_ws();
                std::string k;
                if (!parse_str_raw(k)) return false;
                skip_ws();
                if (pos >= src.size() || src[pos] != ':') return false;
                ++pos;
                Value v;
                if (!parse(v)) return false;
                out.obj[std::move(k)] = std::move(v);
                skip_ws();
                if (pos < src.size() && src[pos] == ',') { ++pos; continue; }
                if (pos < src.size() && src[pos] == '}') { ++pos; return true; }
                return false;
            }
            return false;
        }
        if (c == '-' || (c >= '0' && c <= '9')) {
            size_t start = pos;
            bool neg = (c == '-');
            if (neg) ++pos;
            bool is_float = false;
            while (pos < src.size() && std::isdigit((unsigned char)src[pos])) ++pos;
            if (pos < src.size() && src[pos] == '.') {
                is_float = true;
                ++pos;
                while (pos < src.size() && std::isdigit((unsigned char)src[pos])) ++pos;
            }
            if (pos < src.size() && (src[pos] == 'e' || src[pos] == 'E')) {
                is_float = true;
                ++pos;
                if (pos < src.size() && (src[pos] == '+' || src[pos] == '-')) ++pos;
                while (pos < src.size() && std::isdigit((unsigned char)src[pos])) ++pos;
            }
            std::string num = src.substr(start, pos - start);
            if (is_float) {
                out = Value::make_double(std::strtod(num.c_str(), nullptr));
            } else if (neg) {
                out = Value::make_int(std::strtoll(num.c_str(), nullptr, 10));
            } else {
                out = Value::make_uint(std::strtoull(num.c_str(), nullptr, 10));
            }
            return true;
        }
        return false;
    }
};

inline bool parse(const std::string& s, Value& out) {
    Parser p(s);
    return p.parse(out);
}

inline std::string escape_str(const std::string& s) {
    std::string out;
    out.reserve(s.size() + 2);
    out.push_back('"');
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                } else {
                    out.push_back((char)c);
                }
        }
    }
    out.push_back('"');
    return out;
}

inline void dump_to(const Value& v, std::string& out) {
    char buf[64];
    switch (v.type) {
        case Value::NUL: out += "null"; break;
        case Value::BOOL: out += (v.b ? "true" : "false"); break;
        case Value::UINT: std::snprintf(buf, sizeof(buf), "%llu", (unsigned long long)v.u); out += buf; break;
        case Value::INT: std::snprintf(buf, sizeof(buf), "%lld", (long long)v.i); out += buf; break;
        case Value::DOUBLE: std::snprintf(buf, sizeof(buf), "%.6g", v.d); out += buf; break;
        case Value::STR: out += escape_str(v.s); break;
        case Value::ARR:
            out.push_back('[');
            for (size_t i = 0; i < v.arr.size(); ++i) {
                if (i) out.push_back(',');
                dump_to(v.arr[i], out);
            }
            out.push_back(']');
            break;
        case Value::OBJ:
            out.push_back('{');
            bool first = true;
            for (const auto& kv : v.obj) {
                if (!first) out.push_back(',');
                first = false;
                out += escape_str(kv.first);
                out.push_back(':');
                dump_to(kv.second, out);
            }
            out.push_back('}');
            break;
    }
}

inline std::string dump(const Value& v) {
    std::string out;
    dump_to(v, out);
    return out;
}

} // namespace mjson
