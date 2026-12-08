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

VERSION = "1.0.0"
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

    def input_gain(self, grp, num):
        try:
            entry = self.io_in.get(grp, {}).get(str(num), {})
        except Exception:
            return None
        g = entry.get("g")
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
        return self.names["bus"].get(str(n), "") or f"BUS{n}"

    def main_name(self, n):
        return self.names["main"].get(str(n), "") or f"MAIN{n}"

    def mtx_name(self, n):
        return self.names["mtx"].get(str(n), "") or f"MTX{n}"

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
            gain = self.input_gain(grp, in_num)
            if gain is not None:
                out["input_gain_db"] = gain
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
                out.append(item)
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
        return {
            "format": "wing-snap-readable/1.0",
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
            ],
            "inputs": self.parse_inputs(),
            "channels": chs,
            "aux": auxs,
            "buses": buses,
            "mains": mains,
            "matrices": mtxs,
            "dca_groups": self.parse_dca(),
            "fx": self.parse_fx(),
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
            f"{b['freq_hz']} Hz {b['gain_db']:+} dB"
            for b in eq["bands"] if b["band"] != "tilt")
        if bands:
            lines.append(f"{indent}EQ ({eq.get('model', 'STD')}): {bands}")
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
                 f"matrices {s['matrices']}, FX active {s['fx_active']}")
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
          f"- FX active: {data['summary']['fx_active']}",
          "",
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
