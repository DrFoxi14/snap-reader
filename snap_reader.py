#!/usr/bin/env python3
"""
wing-snap-reader — Behringer WING .snap -> AI-readable JSON / Markdown / text.

A .snap file from WING-EDIT is already JSON, but it is ~370 KB of dense,
cryptic, mostly-default data: float noise like -2.399999619, -144 for -inf,
empty names, keys like "fdr", "peq", "dynsc". No textual AI can read it well.

This reader turns it into:
  * <name>.readable.json — clean, expanded, only meaningful values
  * <name>.md             — human summary with tables
  * <name>.txt            — compact plain text, best for pasting into
                            ChatGPT / Claude / Gemini / Grok

Rules:
  * round floats to 2 decimals, -144 dB becomes "-inf"
  * drop defaults: EQ bands with 0 dB gain, sends that are off or -inf,
    mains that are off, FX slots with mdl NONE, empty names/tags
  * resolve names: a channel's real label lives in io.in[<grp>][<n>].tags
    (e.g. CH1 source A1 -> "Cor"), DCA tags #D1..#D16 resolve to DCA names,
    BUS / MAIN / MTX numbers resolve to their names
  * stdlib only, no dependencies

Usage:
    python3 snap_reader.py scena.snap
    python3 snap_reader.py scena.snap --out dir/
    python3 snap_reader.py scena.snap --txt-only
    python3 snap_reader.py scena.snap --full   # keep defaults too
"""
import argparse
import json
import sys
from pathlib import Path

VERSION = "1.1.1"
INF_DB = -144.0
# Sends quieter than this are on in the file but inaudible in practice;
# they are omitted (unless --full) so the output stays readable.
SEND_MIN_DB = -60.0


def r2(x):
    """Round a float to 2 decimals; ints stay ints."""
    if isinstance(x, bool):
        return x
    if isinstance(x, (int, float)) and x <= -143.99:
        return "-inf"
    if isinstance(x, int):
        return x
    if isinstance(x, float):
        v = round(x, 2)
        return int(v) if v == int(v) else v
    return x


def is_inf(x):
    return isinstance(x, (int, float)) and x <= -143.99


def fmt_freq(hz):
    """1200.5 -> '1.2k Hz', 250 -> '250 Hz'."""
    if not isinstance(hz, (int, float)):
        return str(hz)
    if hz >= 1000:
        s = f"{hz / 1000:.2f}".rstrip("0").rstrip(".")
        return f"{s}k Hz"
    v = round(hz, 1)
    return f"{int(v) if v == int(v) else v} Hz"


def eq_band_text(b):
    s = f"{fmt_freq(b['freq_hz'])} {b['gain_db']:+} dB"
    q = b.get("q")
    if isinstance(q, (int, float)) and q:
        s += f" Q {q}"
    return s


def clean_params(d, keep=()):
    """Clean an FX / misc param dict: round numbers, drop NONE-ish empties."""
    out = {}
    for k, v in d.items():
        if k in keep:
            out[k] = r2(v)
            continue
        if v in ("NONE", "", None):
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v == 0:
            continue
        if k == "mix" and v == 100:
            continue
        out[k] = r2(v)
    return out


class SnapReader:
    def __init__(self, data, full=False):
        self.raw = data
        self.full = full
        self.ae = data.get("ae_data", {})
        self.io_in = self.ae.get("io", {}).get("in", {})
        # name lookup tables, built once
        self.names = {}
        for sec in ("bus", "main", "mtx", "dca", "aux"):
            self.names[sec] = {
                k: (v.get("name") or "").strip()
                for k, v in self.ae.get(sec, {}).items()
                if isinstance(v, dict)
            }

    # ---- name resolution -------------------------------------------------
    def input_label(self, grp, num):
        """Label of a physical input, e.g. A/1 -> 'Cor'."""
        try:
            entry = self.io_in.get(grp, {}).get(str(num), {})
        except Exception:
            return ""
        return (entry.get("tags") or entry.get("name") or "").strip()

    def input_entry(self, grp, num):
        """Raw io.in entry for a physical input (gain, phantom, polarity)."""
        try:
            return self.io_in.get(grp, {}).get(str(num), {}) or {}
        except Exception:
            return {}

    def input_gain(self, grp, num):
        g = self.input_entry(grp, num).get("g")
        return r2(g) if isinstance(g, (int, float)) and g != 0 else None

    def dca_names(self, tags):
        """'#D1,#D6' -> ['COR', 'GTRS'] (with DCA number)."""
        out = []
        if not tags:
            return out
        for t in str(tags).split(","):
            t = t.strip()
            if t.startswith("#D"):
                n = t[2:]
                name = self.names["dca"].get(n, "")
                out.append(f"DCA{n} {name}".strip())
        return out

    def bus_name(self, n):
        # "" when unnamed: callers already print BUSn, so a fallback here
        # would duplicate it ("BUS9 BUS9").
        return self.names["bus"].get(str(n), "")

    def main_name(self, n):
        return self.names["main"].get(str(n), "")

    def mtx_name(self, n):
        return self.names["mtx"].get(str(n), "")

    # ---- processing blocks ----------------------------------------------
    def parse_eq(self, eq):
        if not eq or not eq.get("on"):
            return None
        bands = []
        # low shelf: lg/lf/lq/leq ; bands 1..6: Ng/Nf/Nq ; high: hg/hf/hq/heq
        specs = [("low", "lg", "lf", "lq", "leq")]
        specs += [(f"band{i}", f"{i}g", f"{i}f", f"{i}q", None) for i in range(1, 7)]
        specs += [("high", "hg", "hf", "hq", "heq")]
        for label, gk, fk, qk, tk in specs:
            g = eq.get(gk, 0)
            if isinstance(g, (int, float)) and g != 0:
                b = {"band": label, "gain_db": r2(g),
                     "freq_hz": r2(eq.get(fk, 0)), "q": r2(eq.get(qk, 0))}
                if tk and eq.get(tk):
                    b["type"] = eq.get(tk)
                bands.append(b)
        if eq.get("tilt"):
            bands.append({"band": "tilt", "gain_db": r2(eq["tilt"])})
        if not bands and not self.full:
            return {"on": True, "model": eq.get("mdl", "STD"),
                    "note": "all bands at 0 dB"}
        out = {"on": True, "model": eq.get("mdl", "STD")}
        if eq.get("mix") not in (None, 100):
            out["mix_percent"] = r2(eq["mix"])
        if bands:
            # sort by frequency so a human / AI reads low -> high,
            # the raw order (low, 1..6, high) is not frequency order
            bands.sort(key=lambda b: b.get("freq_hz", 0)
                       if isinstance(b.get("freq_hz"), (int, float)) else 0)
            out["bands"] = bands
        return out

    def parse_filter(self, flt):
        if not flt:
            return None
        out = {}
        if flt.get("lc"):
            out["low_cut_hz"] = r2(flt.get("lcf", 0))
        if flt.get("hc"):
            out["high_cut_hz"] = r2(flt.get("hcf", 0))
        if flt.get("tilt"):
            out["tilt_db"] = r2(flt["tilt"])
        return out or None

    def parse_dyn(self, dyn, kind):
        """Dynamics / gate, model-aware.

        WING models have different parameters: COMP has thr/ratio,
        LA has ingain/peak, L100 has ingain/gr, DS902 gate has f/range.
        So keep every non-default parameter instead of a fixed list.
        """
        if not dyn or not dyn.get("on"):
            return None
        params = clean_params({k: v for k, v in dyn.items()
                               if k not in ("on", "mdl")})
        out = {"model": dyn.get("mdl", kind)}
        out.update(params)
        return out

    def parse_sends(self, send, section):
        """Only sends that are on, above -inf, and louder than -60 dB.
        Returns two lists."""
        buses, mtxs = [], []
        for key, s in (send or {}).items():
            if not isinstance(s, dict) or not s.get("on"):
                continue
            lvl = s.get("lvl", -144)
            if is_inf(lvl) and not self.full:
                continue
            if isinstance(lvl, (int, float)) and lvl < SEND_MIN_DB \
                    and not self.full:
                continue
            item = {"level_db": r2(lvl)}
            if s.get("mode"):
                item["mode"] = s["mode"]
            if s.get("pan"):
                item["pan"] = r2(s["pan"])
            if str(key).startswith("MX"):
                n = str(key)[2:]
                item["target"] = f"MTX{n} {self.mtx_name(n)}".strip()
                mtxs.append(item)
            else:
                item["target"] = f"BUS{key} {self.bus_name(key)}".strip()
                buses.append(item)
        return buses, mtxs

    def parse_mains(self, main):
        out = []
        for key, m in (main or {}).items():
            if not isinstance(m, dict) or not m.get("on"):
                continue
            lvl = m.get("lvl", 0)
            if is_inf(lvl) and not self.full:
                continue
            out.append({"target": f"MAIN{key} {self.main_name(key)}".strip(),
                        "level_db": r2(lvl)})
        return out

    def parse_channel(self, sec, num, ch):
        """Generic strip for ch / aux / bus / main / mtx."""
        out = {"id": f"{sec.upper()}{num}"}
        name = (ch.get("name") or "").strip()
        # source + resolved label (channels and aux only)
        conn = (ch.get("in") or {}).get("conn", {})
        grp, in_num = conn.get("grp"), conn.get("in")
        source = ""
        label = name
        if grp and grp != "OFF" and in_num is not None:
            source = f"{grp}{in_num}"
            resolved = self.input_label(grp, in_num)
            if resolved:
                label = resolved
            entry = self.input_entry(grp, in_num)
            gain = entry.get("g")
            if isinstance(gain, (int, float)) and gain != 0:
                out["input_gain_db"] = r2(gain)
            if entry.get("vph"):
                out["phantom_48v"] = True
            if entry.get("pol"):
                out["polarity_inverted"] = True
            if entry.get("mode"):
                out["input_mode"] = entry["mode"]
        # channel-side input settings: invert, trim, delay (alignment)
        chset = (ch.get("in") or {}).get("set") or {}
        if chset.get("inv"):
            out["polarity_inverted"] = True
        if chset.get("dlyon") and chset.get("dly"):
            out["input_delay_ms"] = r2(chset["dly"])
        if chset.get("trim"):
            out["trim_db"] = r2(chset["trim"])
        # bus / main / matrix output delay (speaker alignment) + mono mode
        dly = ch.get("dly") or {}
        if dly.get("on") and dly.get("dly"):
            out["output_delay_ms"] = r2(dly["dly"])
        if ch.get("busmono"):
            out["mono"] = True
        if source:
            out["source"] = source
        if label:
            out["name"] = label
        if ch.get("fdr") is not None:
            out["fader_db"] = r2(ch["fdr"])
        if ch.get("pan"):
            out["pan"] = r2(ch["pan"])
        if ch.get("mute"):
            out["muted"] = True
        if ch.get("tags"):
            dcas = self.dca_names(ch["tags"])
            if dcas:
                out["dca_groups"] = dcas
        # processing, only if active
        flt = self.parse_filter(ch.get("flt"))
        if flt:
            out["filter"] = flt
        eq = self.parse_eq(ch.get("eq"))
        if eq:
            out["eq"] = eq
        gate = self.parse_dyn(ch.get("gate"), "gate")
        if gate:
            out["gate"] = gate
        dyn = ch.get("dyn") or {}
        # aux/bus/main dyn without mdl COMP etc. still has on/thr
        comp = self.parse_dyn(dyn, dyn.get("mdl", "comp").lower()
                              if dyn.get("mdl") else "comp")
        if comp:
            out["dynamics"] = comp
        ins = (ch.get("preins") or {})
        if ins.get("on") and ins.get("ins") not in (None, "NONE"):
            out["insert"] = ins["ins"]
        post = (ch.get("postins") or {})
        if post.get("on") and post.get("ins") not in (None, "NONE"):
            out["post_insert"] = post["ins"]
        buses, mtxs = self.parse_sends(ch.get("send"), sec)
        if buses:
            out["sends_to_bus"] = buses
        if mtxs:
            out["sends_to_matrix"] = mtxs
        mains = self.parse_mains(ch.get("main"))
        if mains:
            out["sends_to_main"] = mains
        if ch.get("busmode"):
            out["bus_mode"] = ch["busmode"]
        return out

    def parse_fx(self):
        out = []
        for num, fx in sorted(self.ae.get("fx", {}).items(),
                              key=lambda kv: int(kv[0])):
            mdl = fx.get("mdl", "NONE")
            if mdl in ("NONE", "") and not self.full:
                continue
            params = clean_params({k: v for k, v in fx.items()
                                   if k not in ("mdl", "fxmix")})
            item = {"id": f"FX{num}", "model": mdl}
            if fx.get("fxmix") not in (None, 100):
                item["mix_percent"] = r2(fx["fxmix"])
            if params:
                item["parameters"] = params
            out.append(item)
        return out

    def parse_inputs(self):
        """Only physical inputs that have a label, a name, or a gain."""
        out = []
        for grp, entries in self.io_in.items():
            if not isinstance(entries, dict):
                continue
            for num, e in entries.items():
                if not isinstance(e, dict):
                    continue
                label = (e.get("tags") or e.get("name") or "").strip()
                gain = e.get("g", 0)
                if not label and (not isinstance(gain, (int, float)) or gain == 0):
                    if not self.full:
                        continue
                item = {"source": f"{grp}{num}"}
                if label:
                    item["label"] = label
                if e.get("mode"):
                    item["mode"] = e["mode"]
                if isinstance(gain, (int, float)) and gain != 0:
                    item["gain_db"] = r2(gain)
                if e.get("mute"):
                    item["muted"] = True
                if e.get("vph"):
                    item["phantom_48v"] = True
                if e.get("pol"):
                    item["polarity_inverted"] = True
                out.append(item)
        return out

    def resolve_source(self, grp, num):
        """'BUS1' -> 'BUS1 <name>'; input groups resolve to their label."""
        if grp == "BUS":
            return f"BUS{num} {self.bus_name(num)}".strip()
        if grp == "MAIN":
            return f"MAIN{num} {self.main_name(num)}".strip()
        if grp == "MTX":
            return f"MTX{num} {self.mtx_name(num)}".strip()
        if grp == "MON":
            return f"MON{num}"
        if grp in self.io_in:
            label = self.input_label(grp, num)
            return f"{grp}{num} {label}".strip()
        return f"{grp}{num}"

    def parse_outputs(self):
        """Physical output patching (io.out): which output gets which source.
        OFF entries are omitted; the raw list keeps every patched output."""
        out = []
        io_out = self.ae.get("io", {}).get("out", {})
        for grp, entries in sorted(io_out.items()):
            if not isinstance(entries, dict):
                continue
            for num, e in sorted(entries.items(),
                                 key=lambda kv: int(kv[0])
                                 if str(kv[0]).isdigit() else 0):
                if not isinstance(e, dict):
                    continue
                sgrp, snum = e.get("grp"), e.get("in")
                if not sgrp or sgrp == "OFF":
                    continue
                out.append({"output": f"{grp}{num}",
                            "source": self.resolve_source(sgrp, snum)})
        return out

    def parse_system(self):
        """System-level facts the scene does know: monitor delays (speaker
        alignment) and the WING-LIVE recorder card (multitrack capability)."""
        out = {}
        mons = []
        for num, m in sorted((self.ae.get("cfg", {}).get("mon", {}) or {}).items(),
                             key=lambda kv: int(kv[0])
                             if str(kv[0]).isdigit() else 0):
            if not isinstance(m, dict):
                continue
            dly = m.get("dly") or {}
            src = str(m.get("src", ""))
            item = {"id": f"MON{num}"}
            if src:
                parts = src.split(".")
                if len(parts) == 2 and parts[0] == "MAIN":
                    item["source"] = (f"MAIN{parts[1]} "
                                      f"{self.main_name(parts[1])}").strip()
                else:
                    item["source"] = src
            if dly.get("on"):
                item["delay_m"] = r2(dly.get("m", 0))
            if m.get("dim"):
                item["dim_db"] = r2(m["dim"])
            if item.get("source") or item.get("delay_m") is not None:
                mons.append(item)
        if mons:
            out["monitors"] = mons
        wl = (self.ae.get("cards", {}) or {}).get("wlive") or {}
        if isinstance(wl, dict) and wl:
            card = {"card": "WING-LIVE"}
            cfgs = [v.get("cfg", {}) for v in wl.values()
                    if isinstance(v, dict) and isinstance(v.get("cfg"), dict)]
            tracks = [c.get("rectracks") for c in cfgs if c.get("rectracks")]
            if tracks:
                card["record_tracks"] = tracks[0]
            modes = [c.get("playmode") for c in cfgs if c.get("playmode")]
            if modes:
                card["play_mode"] = modes[0]
            out["recorder_card"] = card
        # mixer-wide facts: sample rate / clock, USB audio, USB recorder,
        # automix groups (config-level; per-channel automix assignment is
        # not stored in the scene)
        glob = self.raw.get("ae_globals") or {}
        if glob.get("clkrate"):
            out["sample_rate_hz"] = glob["clkrate"]
        if glob.get("clksrc"):
            out["clock_source"] = glob["clksrc"]
        if glob.get("usbacfg"):
            out["usb_audio"] = glob["usbacfg"]
        rec = self.ae.get("rec") or {}
        if rec.get("resolution") or rec.get("channels"):
            out["recorder_usb"] = {
                "resolution_bit": rec.get("resolution"),
                "channels": rec.get("channels"),
            }
        amix = (self.ae.get("cfg", {}) or {}).get("amix") or {}
        if amix:
            out["automix"] = {"x": bool(amix.get("x")),
                              "y": bool(amix.get("y"))}
        return out

    def parse_dca(self):
        out = []
        for num, v in sorted(self.ae.get("dca", {}).items(),
                             key=lambda kv: int(kv[0])):
            name = (v.get("name") or "").strip()
            if not name and not self.full:
                continue
            members = [f"CH{k}" for k, ch in self.ae.get("ch", {}).items()
                       if f"#D{num}" in str(ch.get("tags", "")).split(",")]
            item = {"id": f"DCA{num}"}
            if name:
                item["name"] = name
            if v.get("mute"):
                item["muted"] = True
            if v.get("fdr") is not None:
                item["fader_db"] = r2(v["fdr"])
            if members:
                item["members"] = members
            out.append(item)
        return out

    # ---- top level --------------------------------------------------------
    def to_readable(self):
        ae = self.ae
        chs = [self.parse_channel("ch", n, v)
               for n, v in sorted(ae.get("ch", {}).items(), key=lambda kv: int(kv[0]))]
        auxs = [self.parse_channel("aux", n, v)
                for n, v in sorted(ae.get("aux", {}).items(), key=lambda kv: int(kv[0]))]
        buses = [self.parse_channel("bus", n, v)
                 for n, v in sorted(ae.get("bus", {}).items(), key=lambda kv: int(kv[0]))]
        mains = [self.parse_channel("main", n, v)
                 for n, v in sorted(ae.get("main", {}).items(), key=lambda kv: int(kv[0]))]
        mtxs = [self.parse_channel("mtx", n, v)
                for n, v in sorted(ae.get("mtx", {}).items(), key=lambda kv: int(kv[0]))]
        muted_ch = [c["id"] for c in chs if c.get("muted")]
        outputs = self.parse_outputs()
        return {
            "format": "wing-snap-readable/1.1.1",
            "source_file": {
                "type": self.raw.get("type"),
                "mixer": self.raw.get("creator_name"),
                "model": self.raw.get("creator_model"),
                "editor_version": self.raw.get("creator_version"),
            },
            "summary": {
                "channels": len(chs),
                "channels_muted": muted_ch,
                "aux_inputs": len(auxs),
                "buses": len(buses),
                "mains": len(mains),
                "matrices": len(mtxs),
                "fx_active": len(self.parse_fx()),
                "outputs_patched": len(outputs),
            },
            "notes": [
                "fader_db / level_db in dB; '-inf' means -144 dB in the file",
                "only non-default values are kept: EQ bands at 0 dB, "
                "sends that are off, and FX slots with model NONE are omitted",
                f"sends quieter than {SEND_MIN_DB} dB are omitted "
                "(use --full to keep them)",
                "channel names are resolved from the physical input label "
                "(io.in), e.g. CH1 source A1 -> 'Cor'; "
                "DCA tags #D1..#D16 are resolved to DCA names",
                "polarity is reported per input (io.in pol + channel inv); "
                "no inverted polarity in this scene means phase is not "
                "the problem here, it is not missing data",
                "output patching (io.out) and monitor delays are included; "
                "speaker/mic models, positions and recordings are NOT in "
                "a .snap file — they must come from the room, not the mixer",
            ],
            "inputs": self.parse_inputs(),
            "channels": chs,
            "aux": auxs,
            "buses": buses,
            "mains": mains,
            "matrices": mtxs,
            "dca_groups": self.parse_dca(),
            "fx": self.parse_fx(),
            "outputs": outputs,
            "system": self.parse_system(),
        }


# ---- text / markdown renderers -------------------------------------------
def fmt_db(v):
    return "-inf" if v == "-inf" else f"{v} dB"


def channel_line(c):
    parts = [c["id"]]
    if c.get("name"):
        parts.append(c["name"])
    if c.get("source"):
        parts.append(f"({c['source']})")
    parts.append(f"fader {fmt_db(c.get('fader_db', '-inf'))}")
    if c.get("input_gain_db") is not None:
        parts.append(f"gain {c['input_gain_db']:+} dB")
    if c.get("phantom_48v"):
        parts.append("48V")
    if c.get("polarity_inverted"):
        parts.append("Ø inverted")
    if c.get("output_delay_ms") is not None:
        parts.append(f"delay {c['output_delay_ms']} ms")
    if c.get("mono"):
        parts.append("MONO")
    if c.get("pan"):
        parts.append(f"pan {c['pan']}")
    if c.get("muted"):
        parts.append("MUTED")
    if c.get("dca_groups"):
        parts.append("DCA: " + ", ".join(c["dca_groups"]))
    return " ".join(parts)


def channel_details(c, indent="  "):
    lines = []
    if c.get("filter"):
        f = c["filter"]
        bits = []
        if f.get("low_cut_hz"):
            bits.append(f"low-cut {f['low_cut_hz']} Hz")
        if f.get("high_cut_hz"):
            bits.append(f"high-cut {f['high_cut_hz']} Hz")
        if bits:
            lines.append(f"{indent}Filter: {', '.join(bits)}")
    eq = c.get("eq")
    if eq and eq.get("bands"):
        bands = ", ".join(
            eq_band_text(b)
            for b in eq["bands"] if b["band"] != "tilt")
        if bands:
            lines.append(f"{indent}EQ ({eq.get('model', 'STD')}): {bands}")
    if c.get("insert"):
        lines.append(f"{indent}Insert (pre): {c['insert']}")
    if c.get("post_insert"):
        lines.append(f"{indent}Insert (post): {c['post_insert']}")
    if c.get("input_delay_ms") is not None:
        lines.append(f"{indent}Input delay: {c['input_delay_ms']} ms")
    dyn = c.get("dynamics")
    if dyn:
        params = ", ".join(f"{k}={v}" for k, v in dyn.items()
                           if k != "model")
        lines.append(f"{indent}Comp ({dyn.get('model', '')})"
                     f"{': ' + params if params else ''}")
    gate = c.get("gate")
    if gate:
        params = ", ".join(f"{k}={v}" for k, v in gate.items()
                           if k != "model")
        lines.append(f"{indent}Gate ({gate.get('model', '')})"
                     f"{': ' + params if params else ''}")
    for key, label in (("sends_to_bus", "Sends bus"),
                       ("sends_to_matrix", "Sends matrix"),
                       ("sends_to_main", "Sends main")):
        sends = c.get(key)
        if sends:
            txt = ", ".join(f"{s['target']} {fmt_db(s['level_db'])}"
                            + (f" {s['mode']}" if s.get("mode") else "")
                            for s in sends)
            lines.append(f"{indent}{label}: {txt}")
    return lines


def collapse_outputs(outputs):
    """Collapse consecutive 1:1 output runs: CRD 1-32 <- A 1-32."""
    import re

    def split_id(s):
        m = re.match(r"([A-Za-z]+)(\d+)$", s)
        return (m.group(1), int(m.group(2))) if m else (s, 0)

    runs = []
    for o in outputs:
        og, on = split_id(o["output"])
        stok = o["source"].split(" ")[0]
        sg, sn = split_id(stok)
        key = (og, sg)
        if (runs and runs[-1]["key"] == key
                and runs[-1]["o_end"] + 1 == on
                and runs[-1]["s_end"] + 1 == sn):
            runs[-1]["o_end"] = on
            runs[-1]["s_end"] = sn
        else:
            runs.append({"key": key, "o_start": on, "o_end": on,
                         "s_start": sn, "s_end": sn, "label": o["source"]})
    lines = []
    for r in runs:
        og, sg = r["key"]
        if r["o_start"] == r["o_end"]:
            lines.append(f"{og}{r['o_start']} <- {r['label']}")
        else:
            lines.append(f"{og}{r['o_start']}-{r['o_end']} "
                         f"<- {sg}{r['s_start']}-{r['s_end']}")
    return lines


def input_line(i):
    bits = [i["source"]]
    if i.get("label"):
        bits.append(i["label"])
    if i.get("gain_db") is not None:
        bits.append(f"gain {i['gain_db']:+} dB")
    if i.get("mode"):
        bits.append(f"mode {i['mode']}")
    if i.get("phantom_48v"):
        bits.append("48V")
    if i.get("polarity_inverted"):
        bits.append("Ø inverted")
    if i.get("muted"):
        bits.append("MUTED")
    return " ".join(bits)


def to_text(data):
    src = data["source_file"]
    lines = [f"WING snapshot — {src.get('mixer')} "
             f"({src.get('model')}, {src.get('editor_version')}, {src.get('type')})",
             ""]
    s = data["summary"]
    lines.append(f"Channels: {s['channels']} "
                 f"({len(s['channels_muted'])} muted: "
                 f"{', '.join(s['channels_muted']) or 'none'}), "
                 f"buses {s['buses']}, mains {s['mains']}, "
                 f"matrices {s['matrices']}, FX active {s['fx_active']}, "
                 f"outputs patched {s.get('outputs_patched', 0)}")
    lines.append("")
    lines.append("INPUTS")
    for i in data.get("inputs", []):
        lines.append(input_line(i))
    lines.append("")
    lines.append("CHANNELS")
    for c in data["channels"]:
        lines.append(channel_line(c))
        lines.extend(channel_details(c))
    for sec, title in (("aux", "AUX INPUTS"), ("buses", "BUSES"),
                       ("mains", "MAINS"), ("matrices", "MATRICES")):
        lines.append("")
        lines.append(title)
        for c in data[sec]:
            lines.append(channel_line(c))
            lines.extend(channel_details(c))
    lines.append("")
    lines.append("DCA GROUPS")
    for d in data["dca_groups"]:
        members = ", ".join(d.get("members", []))
        lines.append(f"{d['id']} {d.get('name', '')} "
                     f"fader {fmt_db(d.get('fader_db', '-inf'))}"
                     f"{' MUTED' if d.get('muted') else ''}"
                     f"{' — ' + members if members else ''}")
    lines.append("")
    lines.append("FX")
    for f in data["fx"]:
        params = ", ".join(f"{k}={v}" for k, v in f.get("parameters", {}).items())
        lines.append(f"{f['id']} {f['model']}"
                     f"{' — ' + params if params else ''}")
    if data.get("outputs"):
        lines.append("")
        lines.append("OUTPUT PATCHING")
        lines.extend(collapse_outputs(data["outputs"]))
    sysinfo = data.get("system") or {}
    if sysinfo:
        lines.append("")
        lines.append("SYSTEM")
        for m in sysinfo.get("monitors", []):
            bits = [m["id"]]
            if m.get("source"):
                bits.append(f"listens to {m['source']}")
            if m.get("delay_m") is not None:
                bits.append(f"delay {m['delay_m']} m ON")
            if m.get("dim_db"):
                bits.append(f"dim {m['dim_db']} dB")
            lines.append(" ".join(bits))
        card = sysinfo.get("recorder_card")
        if card:
            lines.append(f"Recorder card: {card.get('card')} — "
                         f"{card.get('record_tracks')}-track record, "
                         f"play mode {card.get('play_mode')}")
        if sysinfo.get("sample_rate_hz"):
            lines.append(f"Sample rate: {sysinfo['sample_rate_hz']} Hz, "
                         f"clock {sysinfo.get('clock_source')}, "
                         f"USB audio {sysinfo.get('usb_audio')}")
        usb = sysinfo.get("recorder_usb")
        if usb:
            lines.append(f"USB recorder: {usb.get('resolution_bit')}-bit, "
                         f"{usb.get('channels')} channels")
        amix = sysinfo.get("automix")
        if amix:
            lines.append(f"Automix: X {'on' if amix.get('x') else 'off'}, "
                         f"Y {'on' if amix.get('y') else 'off'} (config)")
    return "\n".join(lines) + "\n"


def to_markdown(data):
    src = data["source_file"]
    md = [f"# WING snapshot — {src.get('mixer')}",
          "",
          f"Model: {src.get('model')}, editor {src.get('editor_version')}, "
          f"type `{src.get('type')}`. Generated by wing-snap-reader.",
          "",
          "## Summary",
          "",
          f"- Channels: {data['summary']['channels']} "
          f"(muted: {', '.join(data['summary']['channels_muted']) or 'none'})",
          f"- Buses: {data['summary']['buses']}, mains: "
          f"{data['summary']['mains']}, matrices: {data['summary']['matrices']}",
          f"- FX active: {data['summary']['fx_active']}, "
          f"outputs patched: {data['summary'].get('outputs_patched', 0)}",
          "",
          "## Inputs",
          "",
          "| Source | Label | Gain | Mode | 48V | Polarity | Muted |",
          "|---|---|---|---|---|---|---|"]
    for i in data.get("inputs", []):
        md.append(f"| {i['source']} | {i.get('label', '')} | "
                  f"{i.get('gain_db', '')} | {i.get('mode', '')} | "
                  f"{'yes' if i.get('phantom_48v') else ''} | "
                  f"{'inverted' if i.get('polarity_inverted') else ''} | "
                  f"{'yes' if i.get('muted') else ''} |")
    md += ["",
           "## Channels",
          "",
          "| CH | Source | Name | Fader | Pan | Muted | DCA |",
          "|---|---|---|---|---|---|---|"]
    for c in data["channels"]:
        md.append(f"| {c['id']} | {c.get('source', '')} | {c.get('name', '')} | "
                  f"{c.get('fader_db', '')} | {c.get('pan', '')} | "
                  f"{'yes' if c.get('muted') else ''} | "
                  f"{', '.join(c.get('dca_groups', []))} |")
    md += ["", "### Channel details (only active processing / sends)",
           ""]
    for c in data["channels"]:
        det = channel_details(c)
        if det:
            md.append(f"**{c['id']} {c.get('name', '')}**")
            md.extend(f"- {d.strip()}" for d in det)
            md.append("")
    for sec, title in (("aux", "Aux inputs"), ("buses", "Buses"),
                       ("mains", "Mains"), ("matrices", "Matrices")):
        md += ["", f"## {title}", "",
               "| ID | Name | Fader | Muted |",
               "|---|---|---|---|"]
        for c in data[sec]:
            md.append(f"| {c['id']} | {c.get('name', '')} | "
                      f"{c.get('fader_db', '')} | "
                      f"{'yes' if c.get('muted') else ''} |")
    md += ["", "## DCA groups", ""]
    for d in data["dca_groups"]:
        md.append(f"- **{d['id']} {d.get('name', '')}** — fader "
                  f"{d.get('fader_db', '')}"
                  f"{' MUTED' if d.get('muted') else ''} — "
                  f"{', '.join(d.get('members', []))}")
    md += ["", "## FX", ""]
    for f in data["fx"]:
        params = ", ".join(f"{k}={v}" for k, v in f.get("parameters", {}).items())
        md.append(f"- **{f['id']} {f['model']}**"
                  f"{' — ' + params if params else ''}")
    if data.get("outputs"):
        md += ["", "## Output patching", ""]
        md.extend(f"- {line}" for line in collapse_outputs(data["outputs"]))
    sysinfo = data.get("system") or {}
    if sysinfo:
        md += ["", "## System", ""]
        for m in sysinfo.get("monitors", []):
            bits = [f"**{m['id']}**"]
            if m.get("source"):
                bits.append(f"listens to {m['source']}")
            if m.get("delay_m") is not None:
                bits.append(f"delay {m['delay_m']} m ON")
            if m.get("dim_db"):
                bits.append(f"dim {m['dim_db']} dB")
            md.append("- " + " — ".join(bits))
        card = sysinfo.get("recorder_card")
        if card:
            md.append(f"- Recorder card: **{card.get('card')}** — "
                      f"{card.get('record_tracks')}-track record, "
                      f"play mode {card.get('play_mode')}")
        if sysinfo.get("sample_rate_hz"):
            md.append(f"- Sample rate: **{sysinfo['sample_rate_hz']} Hz**, "
                      f"clock {sysinfo.get('clock_source')}, "
                      f"USB audio {sysinfo.get('usb_audio')}")
        usb = sysinfo.get("recorder_usb")
        if usb:
            md.append(f"- USB recorder: {usb.get('resolution_bit')}-bit, "
                      f"{usb.get('channels')} channels")
        amix = sysinfo.get("automix")
        if amix:
            md.append(f"- Automix: X {'on' if amix.get('x') else 'off'}, "
                      f"Y {'on' if amix.get('y') else 'off'} (config)")
    md.append("")
    return "\n".join(md)


def main(argv=None):
    ap = argparse.ArgumentParser(description="WING .snap -> readable JSON/MD/TXT")
    ap.add_argument("snap", type=Path, help=".snap file (WING-EDIT JSON)")
    ap.add_argument("--out", type=Path, default=None,
                    help="output directory (default: same as input)")
    ap.add_argument("--full", action="store_true",
                    help="keep defaults / inactive values too")
    ap.add_argument("--txt-only", action="store_true")
    ap.add_argument("--json-only", action="store_true")
    ap.add_argument("--md-only", action="store_true")
    args = ap.parse_args(argv)

    try:
        data = json.loads(args.snap.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"error: cannot read {args.snap}: {e}", file=sys.stderr)
        return 1
    if data.get("type", "").startswith("snapshot") is False and "ae_data" not in data:
        print("warning: this does not look like a WING snapshot "
              "(no ae_data)", file=sys.stderr)

    readable = SnapReader(data, full=args.full).to_readable()
    outdir = args.out or args.snap.parent
    outdir.mkdir(parents=True, exist_ok=True)
    stem = args.snap.stem
    made = []
    if not args.txt_only and not args.md_only:
        p = outdir / f"{stem}.readable.json"
        p.write_text(json.dumps(readable, indent=2, ensure_ascii=False) + "\n",
                     encoding="utf-8")
        made.append(p)
    if not args.txt_only and not args.json_only:
        p = outdir / f"{stem}.md"
        p.write_text(to_markdown(readable), encoding="utf-8")
        made.append(p)
    if not args.json_only and not args.md_only:
        p = outdir / f"{stem}.txt"
        p.write_text(to_text(readable), encoding="utf-8")
        made.append(p)
    orig = args.snap.stat().st_size
    total = sum(p.stat().st_size for p in made)
    print(f"{args.snap.name} ({orig/1024:.0f} KB) -> "
          + ", ".join(f"{p.name} ({p.stat().st_size/1024:.1f} KB)" for p in made))
    print(f"total readable output: {total/1024:.1f} KB "
          f"({100*total/max(orig,1):.0f}% of original)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
