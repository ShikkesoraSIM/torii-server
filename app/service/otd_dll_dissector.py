"""Static PE / ECMA-335 .NET OTD Plugin DLL Dissector & Sandboxed C# Decompiler.

Safely dissects untrusted OpenTabletDriver plugin .dll binaries without ever executing
them: parses PE headers, native import tables, ECMA-335 CLI metadata tables (#~, #Strings,
#US, #Blob), P/Invoke ImplMaps, TypeRefs/MemberRefs, and runs the isolated
`torii-otd-decompile` (ICSharpCode.Decompiler) binary to produce full C# source code.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import struct
import tempfile
import logging
from pathlib import Path
from typing import Any

try:
    from app.log import log
    logger = log("OtdDllDissector")
except Exception:
    logger = logging.getLogger("OtdDllDissector")

MAX_RAW_DLL_BYTES = 1_572_864  # 1.5 MB hard cap (OTD filter DLLs are typically 6 KB - 150 KB)

_MACHINE_NAMES: dict[int, str] = {
    0x014C: "x86 (32-bit)",
    0x8664: "x64 (AMD64)",
    0xAA64: "ARM64",
    0x01C4: "ARMv7",
}

# ECMA-335 Table IDs (II.22)
_TBL_MODULE = 0x00
_TBL_TYPEREF = 0x01
_TBL_TYPEDEF = 0x02
_TBL_FIELD = 0x04
_TBL_METHODDEF = 0x06
_TBL_PARAM = 0x08
_TBL_INTERFACEIMPL = 0x09
_TBL_MEMBERREF = 0x0A
_TBL_CONSTANT = 0x0B
_TBL_CUSTOMATTRIBUTE = 0x0C
_TBL_FIELDMARSHAL = 0x0D
_TBL_DECLSECURITY = 0x0E
_TBL_CLASSLAYOUT = 0x0F
_TBL_FIELDLAYOUT = 0x10
_TBL_STANDALONESIG = 0x11
_TBL_EVENTMAP = 0x12
_TBL_EVENT = 0x14
_TBL_PROPERTYMAP = 0x15
_TBL_PROPERTY = 0x17
_TBL_METHODSEMANTICS = 0x18
_TBL_METHODIMPL = 0x19
_TBL_MODULEREF = 0x1A
_TBL_TYPESPEC = 0x1B
_TBL_IMPLMAP = 0x1C
_TBL_FIELDRVA = 0x1D
_TBL_ASSEMBLY = 0x20
_TBL_ASSEMBLYPROCESSOR = 0x21
_TBL_ASSEMBLYOS = 0x22
_TBL_ASSEMBLYREF = 0x23

# High-risk external capabilities no legitimate tablet math filter should ever import
_THREAT_RULES: list[tuple[str, str, tuple[str, ...]]] = [
    (
        "memory_access",
        "critical",
        (
            "readprocessmemory",
            "writeprocessmemory",
            "openprocess",
            "ntreadvirtualmemory",
            "ntwritevirtualmemory",
            "virtualallocex",
            "virtualprotectex",
            "createremotethread",
        ),
    ),
    (
        "screen_capture",
        "critical",
        (
            "copyfromscreen",
            "bitblt",
            "stretchblt",
            "getpixel",
            "printwindow",
            "idxgioutputduplication",
            "desktopduplication",
        ),
    ),
    (
        "input_injection",
        "critical",
        (
            "sendinput",
            "mouse_event",
            "keybd_event",
            "ntusersendinput",
            "setcursorpos",
        ),
    ),
    (
        "hooking_engine",
        "critical",
        (
            "harmonylib",
            "0harmony",
            "monomod",
            "minhook",
            "detours",
            "easyhook",
            "corehook",
            "melonloader",
            "bepinex",
        ),
    ),
    (
        "kernel_input_driver",
        "critical",
        (
            "rzctl",
            "ghub_mouse",
            "ibinputsimulator",
            "interception",
            "dd64.dll",
            "dd32.dll",
            "ddxoft",
            "kmnet",
        ),
    ),
    (
        "hardware_serial_spoofer",
        "critical",
        (
            "system.io.ports",
            "serialport",
        ),
    ),
    (
        "process_hook",
        "suspicious",
        (
            "setwindowshookex",
            "getasynckeystate",
            "getkeystate",
            "findwindow",
            "getforegroundwindow",
        ),
    ),
    (
        "ipc_external",
        "suspicious",
        (
            "system.net.sockets",
            "system.net.http",
            "system.net.websockets",
            "httpclient",
            "udpclient",
            "tcpclient",
            "clientwebsocket",
            "namedpipeclientstream",
            "namedpipeserverstream",
            "memorymappedfile",
        ),
    ),
    (
        "process_inspection",
        "review",
        (
            "system.diagnostics.process",
            "getprocessesbyname",
            "getprocesses",
            "mainmodule",
        ),
    ),
    (
        "dynamic_code",
        "review",
        (
            "system.reflection.emit",
            "dynamicmethod",
            "assembly.load",
            "getdelegateforfunctionpointer",
        ),
    ),
]

# Prohibited cheat & stop-assist plugin identifiers -> automatic RED ("banned") classification
_AUTO_BAN_IDENTIFIERS: tuple[str, ...] = (
    "rawstopassist",
    "stopassist",
    "stop_assist",
    "stop-assist",
    "aimassistplugin",
    "aimassist",
    "aim_assist",
    "aim-assist",
    "aimbot",
    "autoaim",
    "targetsnap",
    "targetpull",
    "circlemagnet",
    "notesnap",
    "relaxplugin",
    "autorelax",
    "triggerbot",
    "timewarp",
    "otdhardwaremouse",
    "osussist",
    "freedomcheat",
    "maplecheat",
    "aikacheat",
)

# High-value official OTD filter filenames targeted by filename-spoofing cheats (e.g. AimAssistPlugin -> Reconstructor.dll)
_EXPECTED_OFFICIAL_ASSEMBLIES: dict[str, set[str]] = {
    "reconstructor": {"reconstructor"},
    "radialfollow": {"radialfollow"},
    "devocubfilters": {"devocubfilters", "tabletdriverfilters"},
    "hawkufilters": {"hawkufilters", "tabletdriverfilters"},
    "temporalresampler": {"temporalresampler"},
}


def _rva_to_offset(rva: int, sections: list[tuple[str, int, int, int, int]]) -> int | None:
    for _name, vaddr, vsize, raw_ptr, raw_size in sections:
        span = max(vsize, raw_size)
        if vaddr <= rva < vaddr + span:
            off = raw_ptr + (rva - vaddr)
            if off >= 0:
                return off
    return None


def _read_cstr(buf: bytes, off: int, max_len: int = 256) -> str:
    if off < 0 or off >= len(buf):
        return ""
    end = buf.find(b"\x00", off, min(len(buf), off + max_len))
    if end == -1:
        end = min(len(buf), off + max_len)
    return buf[off:end].decode("utf-8", errors="replace")


def _read_compressed_uint(buf: bytes, pos: int) -> tuple[int, int]:
    if pos >= len(buf):
        return 0, pos
    b0 = buf[pos]
    if (b0 & 0x80) == 0:
        return b0, pos + 1
    if (b0 & 0xC0) == 0x80 and pos + 1 < len(buf):
        return ((b0 & 0x3F) << 8) | buf[pos + 1], pos + 2
    if (b0 & 0xE0) == 0xC0 and pos + 3 < len(buf):
        return (
            ((b0 & 0x1F) << 24)
            | (buf[pos + 1] << 16)
            | (buf[pos + 2] << 8)
            | buf[pos + 3]
        ), pos + 4
    return 0, pos + 1


def _parse_pe_and_clr(data: bytes) -> dict[str, Any]:
    """Parse PE header, native imports, and ECMA-335 CLI metadata tables without executing code."""
    info: dict[str, Any] = {
        "is_valid_pe": False,
        "is_managed_dotnet": False,
        "machine": "unknown",
        "sections": [],
        "native_imports": [],
        "assembly_name": None,
        "assembly_version": None,
        "assembly_refs": [],
        "type_defs": [],
        "type_refs": [],
        "member_refs": [],
        "pinvokes": [],
        "user_strings": [],
    }
    if len(data) < 0x100 or data[:2] != b"MZ":
        return info

    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off < 0x40 or pe_off + 24 >= len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return info

    info["is_valid_pe"] = True
    machine, num_sections, _ts, _sym_ptr, _num_sym, opt_size, _chars = struct.unpack_from(
        "<HHIIIHH", data, pe_off + 4
    )
    info["machine"] = _MACHINE_NAMES.get(machine, f"0x{machine:04X}")

    opt_off = pe_off + 24
    if opt_off + opt_size > len(data) or opt_size < 96:
        return info

    magic = struct.unpack_from("<H", data, opt_off)[0]
    is_pe32_plus = magic == 0x20B
    dd_base = opt_off + (112 if is_pe32_plus else 96)
    num_rva = struct.unpack_from("<I", data, dd_base - 4)[0]
    num_rva = min(num_rva, 16)

    data_dirs: list[tuple[int, int]] = []
    for i in range(16):
        if i < num_rva and dd_base + (i + 1) * 8 <= opt_off + opt_size:
            rva, sz = struct.unpack_from("<II", data, dd_base + i * 8)
            data_dirs.append((rva, sz))
        else:
            data_dirs.append((0, 0))

    sec_base = opt_off + opt_size
    sections: list[tuple[str, int, int, int, int]] = []
    for i in range(min(num_sections, 32)):
        soff = sec_base + i * 40
        if soff + 40 > len(data):
            break
        raw_name = data[soff : soff + 8].rstrip(b"\x00").decode("ascii", errors="replace")
        vsize, vaddr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, soff + 8)
        sections.append((raw_name, vaddr, vsize, raw_ptr, raw_size))
    info["sections"] = [s[0] for s in sections]

    # 1. Parse Native PE Import Directory (DataDirectory[1])
    imp_rva, imp_sz = data_dirs[1]
    if imp_rva and imp_sz:
        imp_off = _rva_to_offset(imp_rva, sections)
        if imp_off is not None:
            native_imps: list[str] = []
            for idx in range(64):
                desc_off = imp_off + idx * 20
                if desc_off + 20 > len(data):
                    break
                ilt_rva, _ts2, _fwd, name_rva, iat_rva = struct.unpack_from("<IIIII", data, desc_off)
                if ilt_rva == 0 and name_rva == 0 and iat_rva == 0:
                    break
                dll_name_off = _rva_to_offset(name_rva, sections)
                dll_name = _read_cstr(data, dll_name_off, 128) if dll_name_off is not None else "?"
                thunk_rva = ilt_rva or iat_rva
                thunk_off = _rva_to_offset(thunk_rva, sections) if thunk_rva else None
                funcs: list[str] = []
                if thunk_off is not None:
                    step = 8 if is_pe32_plus else 4
                    ord_flag = 1 << (63 if is_pe32_plus else 31)
                    fmt = "<Q" if is_pe32_plus else "<I"
                    for f_idx in range(128):
                        toff = thunk_off + f_idx * step
                        if toff + step > len(data):
                            break
                        val = struct.unpack_from(fmt, data, toff)[0]
                        if val == 0:
                            break
                        if val & ord_flag:
                            funcs.append(f"#{val & 0xFFFF}")
                        else:
                            hint_off = _rva_to_offset(int(val & 0x7FFFFFFF), sections)
                            if hint_off is not None and hint_off + 2 < len(data):
                                fn = _read_cstr(data, hint_off + 2, 128)
                                if fn:
                                    funcs.append(fn)
                if funcs:
                    for fn in funcs[:48]:
                        native_imps.append(f"{dll_name}!{fn}")
                elif dll_name:
                    native_imps.append(dll_name)
            info["native_imports"] = native_imps

    # 2. Parse CLR 2.0 Header (DataDirectory[14]) & ECMA-335 Metadata Root ('BSJB')
    clr_rva, clr_sz = data_dirs[14]
    if not clr_rva or clr_sz < 72:
        return info

    clr_off = _rva_to_offset(clr_rva, sections)
    if clr_off is None or clr_off + 72 > len(data):
        return info

    meta_rva, meta_sz = struct.unpack_from("<II", data, clr_off + 8)
    meta_off = _rva_to_offset(meta_rva, sections)
    if meta_off is None or meta_off + 20 > len(data) or data[meta_off : meta_off + 4] != b"BSJB":
        return info

    info["is_managed_dotnet"] = True
    ver_len = struct.unpack_from("<I", data, meta_off + 12)[0]
    aligned_ver = (ver_len + 3) & ~3
    stm_hdr_pos = meta_off + 16 + aligned_ver
    if stm_hdr_pos + 4 > len(data):
        return info

    _flags, num_streams = struct.unpack_from("<HH", data, stm_hdr_pos)
    pos = stm_hdr_pos + 4
    streams: dict[str, bytes] = {}
    for _ in range(min(num_streams, 16)):
        if pos + 8 > len(data):
            break
        s_off, s_sz = struct.unpack_from("<II", data, pos)
        pos += 8
        s_name = _read_cstr(data, pos, 32)
        name_bytes_len = len(s_name.encode("ascii", errors="replace")) + 1
        pos += (name_bytes_len + 3) & ~3
        abs_s = meta_off + s_off
        if 0 <= abs_s <= len(data) and s_sz >= 0:
            streams[s_name] = data[abs_s : min(len(data), abs_s + s_sz)]

    strings_heap = streams.get("#Strings", b"")
    us_heap = streams.get("#US", b"")
    blob_heap = streams.get("#Blob", b"")
    tilde = streams.get("#~") or streams.get("#-")

    def get_str(idx: int) -> str:
        return _read_cstr(strings_heap, idx, 256) if idx else ""

    # Extract readable user string literals from #US
    if us_heap:
        u_pos = 1
        u_list: list[str] = []
        seen_us: set[str] = set()
        while u_pos < len(us_heap) and len(u_list) < 80:
            slen, next_p = _read_compressed_uint(us_heap, u_pos)
            if slen <= 1 or next_p + slen > len(us_heap):
                u_pos = next_p + max(1, slen)
                continue
            raw_utf16 = us_heap[next_p : next_p + slen - 1]
            u_pos = next_p + slen
            try:
                decoded = raw_utf16.decode("utf-16le", errors="ignore").strip()
                if len(decoded) >= 2 and decoded not in seen_us and any(ch.isalpha() for ch in decoded):
                    seen_us.add(decoded)
                    u_list.append(decoded[:180])
            except Exception:
                pass
        info["user_strings"] = u_list

    if not tilde or len(tilde) < 24:
        return info

    heap_sizes = tilde[6]
    str_sz = 4 if (heap_sizes & 0x01) else 2
    guid_sz = 4 if (heap_sizes & 0x02) else 2
    blob_sz = 4 if (heap_sizes & 0x04) else 2

    valid_mask, _sorted_mask = struct.unpack_from("<QQ", tilde, 8)
    t_pos = 24
    row_counts: dict[int, int] = {}
    for tid in range(64):
        if (valid_mask >> tid) & 1:
            if t_pos + 4 > len(tilde):
                return info
            row_counts[tid] = struct.unpack_from("<I", tilde, t_pos)[0]
            t_pos += 4

    def simple_idx_sz(tid: int) -> int:
        return 4 if row_counts.get(tid, 0) >= 65536 else 2

    def coded_idx_sz(tag_bits: int, tables: tuple[int, ...]) -> int:
        limit = 1 << (16 - tag_bits)
        return 4 if any(row_counts.get(t, 0) >= limit for t in tables) else 2

    def read_idx(buf: bytes, p: int, sz: int) -> tuple[int, int]:
        if sz == 4:
            return struct.unpack_from("<I", buf, p)[0], p + 4
        return struct.unpack_from("<H", buf, p)[0], p + 2

    res_scope_sz = coded_idx_sz(2, (_TBL_MODULE, _TBL_MODULEREF, _TBL_ASSEMBLYREF, _TBL_TYPEREF))
    tdor_sz = coded_idx_sz(2, (_TBL_TYPEDEF, _TBL_TYPEREF, _TBL_TYPESPEC))
    mrp_sz = coded_idx_sz(3, (_TBL_TYPEDEF, _TBL_TYPEREF, _TBL_MODULEREF, _TBL_METHODDEF, _TBL_TYPESPEC))
    hc_sz = coded_idx_sz(2, (_TBL_FIELD, _TBL_PARAM, _TBL_PROPERTY))
    hca_sz = coded_idx_sz(
        5,
        (
            _TBL_METHODDEF,
            _TBL_FIELD,
            _TBL_TYPEREF,
            _TBL_TYPEDEF,
            _TBL_PARAM,
            _TBL_INTERFACEIMPL,
            _TBL_MEMBERREF,
            _TBL_MODULE,
            _TBL_DECLSECURITY,
            _TBL_PROPERTY,
            _TBL_EVENT,
            _TBL_STANDALONESIG,
            _TBL_MODULEREF,
            _TBL_TYPESPEC,
            _TBL_ASSEMBLY,
            _TBL_ASSEMBLYREF,
        ),
    )
    cat_sz = coded_idx_sz(3, (0xFF, 0xFF, _TBL_METHODDEF, _TBL_MEMBERREF, 0xFF))
    hfm_sz = coded_idx_sz(1, (_TBL_FIELD, _TBL_PARAM))
    hds_sz = coded_idx_sz(2, (_TBL_TYPEDEF, _TBL_METHODDEF, _TBL_ASSEMBLY))
    hs_sz = coded_idx_sz(1, (_TBL_EVENT, _TBL_PROPERTY))
    mdor_sz = coded_idx_sz(1, (_TBL_METHODDEF, _TBL_MEMBERREF))
    mf_sz = coded_idx_sz(1, (_TBL_FIELD, _TBL_METHODDEF))

    table_row_sizes: dict[int, int] = {
        _TBL_MODULE: 2 + str_sz + guid_sz * 3,
        _TBL_TYPEREF: res_scope_sz + str_sz * 2,
        _TBL_TYPEDEF: 4 + str_sz * 2 + tdor_sz + simple_idx_sz(_TBL_FIELD) + simple_idx_sz(_TBL_METHODDEF),
        0x03: simple_idx_sz(_TBL_FIELD),
        _TBL_FIELD: 2 + str_sz + blob_sz,
        0x05: simple_idx_sz(_TBL_METHODDEF),
        _TBL_METHODDEF: 4 + 2 + 2 + str_sz + blob_sz + simple_idx_sz(_TBL_PARAM),
        0x07: simple_idx_sz(_TBL_PARAM),
        _TBL_PARAM: 2 + 2 + str_sz,
        _TBL_INTERFACEIMPL: simple_idx_sz(_TBL_TYPEDEF) + tdor_sz,
        _TBL_MEMBERREF: mrp_sz + str_sz + blob_sz,
        _TBL_CONSTANT: 2 + hc_sz + blob_sz,
        _TBL_CUSTOMATTRIBUTE: hca_sz + cat_sz + blob_sz,
        _TBL_FIELDMARSHAL: hfm_sz + blob_sz,
        _TBL_DECLSECURITY: 2 + hds_sz + blob_sz,
        _TBL_CLASSLAYOUT: 2 + 4 + simple_idx_sz(_TBL_TYPEDEF),
        _TBL_FIELDLAYOUT: 4 + simple_idx_sz(_TBL_FIELD),
        _TBL_STANDALONESIG: blob_sz,
        _TBL_EVENTMAP: simple_idx_sz(_TBL_TYPEDEF) + simple_idx_sz(_TBL_EVENT),
        0x13: simple_idx_sz(_TBL_EVENT),
        _TBL_EVENT: 2 + str_sz + tdor_sz,
        _TBL_PROPERTYMAP: simple_idx_sz(_TBL_TYPEDEF) + simple_idx_sz(_TBL_PROPERTY),
        0x16: simple_idx_sz(_TBL_PROPERTY),
        _TBL_PROPERTY: 2 + str_sz + blob_sz,
        _TBL_METHODSEMANTICS: 2 + simple_idx_sz(_TBL_METHODDEF) + hs_sz,
        _TBL_METHODIMPL: simple_idx_sz(_TBL_TYPEDEF) + mdor_sz * 2,
        _TBL_MODULEREF: str_sz,
        _TBL_TYPESPEC: blob_sz,
        _TBL_IMPLMAP: 2 + mf_sz + str_sz + simple_idx_sz(_TBL_MODULEREF),
        _TBL_FIELDRVA: 4 + simple_idx_sz(_TBL_FIELD),
        0x1E: 8,
        0x1F: 4,
        _TBL_ASSEMBLY: 4 + 8 + 4 + blob_sz + str_sz * 2,
        _TBL_ASSEMBLYPROCESSOR: 4,
        _TBL_ASSEMBLYOS: 12,
        _TBL_ASSEMBLYREF: 8 + 4 + blob_sz + str_sz * 2 + blob_sz,
    }

    table_offsets: dict[int, int] = {}
    cur = t_pos
    for tid in sorted(row_counts.keys()):
        rsz = table_row_sizes.get(tid)
        if rsz is None:
            break
        table_offsets[tid] = cur
        cur += rsz * row_counts[tid]
        if cur > len(tilde):
            break

    # TypeRefs (1-based)
    type_ref_names: dict[int, str] = {}
    if _TBL_TYPEREF in table_offsets:
        off = table_offsets[_TBL_TYPEREF]
        rsz = table_row_sizes[_TBL_TYPEREF]
        for i in range(1, min(row_counts[_TBL_TYPEREF], 2048) + 1):
            p = off + (i - 1) * rsz
            if p + rsz > len(tilde):
                break
            _scope, p = read_idx(tilde, p, res_scope_sz)
            tn_idx, p = read_idx(tilde, p, str_sz)
            ns_idx, p = read_idx(tilde, p, str_sz)
            tname = get_str(tn_idx)
            tns = get_str(ns_idx)
            full = f"{tns}.{tname}" if tns else tname
            if full:
                type_ref_names[i] = full
        info["type_refs"] = sorted(set(type_ref_names.values()))

    # ModuleRefs (1-based, for P/Invoke DLL names)
    mod_ref_names: dict[int, str] = {}
    if _TBL_MODULEREF in table_offsets:
        off = table_offsets[_TBL_MODULEREF]
        rsz = table_row_sizes[_TBL_MODULEREF]
        for i in range(1, min(row_counts[_TBL_MODULEREF], 256) + 1):
            p = off + (i - 1) * rsz
            if p + rsz > len(tilde):
                break
            n_idx, _ = read_idx(tilde, p, str_sz)
            mod_ref_names[i] = get_str(n_idx)

    # MethodDefs (1-based)
    method_names: dict[int, str] = {}
    if _TBL_METHODDEF in table_offsets:
        off = table_offsets[_TBL_METHODDEF]
        rsz = table_row_sizes[_TBL_METHODDEF]
        for i in range(1, min(row_counts[_TBL_METHODDEF], 4096) + 1):
            p = off + (i - 1) * rsz + 8
            if p + str_sz > len(tilde):
                break
            n_idx, _ = read_idx(tilde, p, str_sz)
            method_names[i] = get_str(n_idx)

    # TypeDefs (1-based)
    type_defs: list[dict[str, Any]] = []
    if _TBL_TYPEDEF in table_offsets:
        off = table_offsets[_TBL_TYPEDEF]
        rsz = table_row_sizes[_TBL_TYPEDEF]
        f_idx_sz = simple_idx_sz(_TBL_FIELD)
        m_idx_sz = simple_idx_sz(_TBL_METHODDEF)
        raw_tds: list[tuple[str, str, int]] = []
        for i in range(1, min(row_counts[_TBL_TYPEDEF], 512) + 1):
            p = off + (i - 1) * rsz
            if p + rsz > len(tilde):
                break
            p += 4
            tn_idx, p = read_idx(tilde, p, str_sz)
            ns_idx, p = read_idx(tilde, p, str_sz)
            ext_coded, p = read_idx(tilde, p, tdor_sz)
            _f_list, p = read_idx(tilde, p, f_idx_sz)
            m_list, _ = read_idx(tilde, p, m_idx_sz)
            tname = get_str(tn_idx)
            tns = get_str(ns_idx)
            full = f"{tns}.{tname}" if tns else tname
            ext_tag = ext_coded & 0x03
            ext_row = ext_coded >> 2
            base_name = ""
            if ext_tag == 1:
                base_name = type_ref_names.get(ext_row, "")
            raw_tds.append((full, base_name, m_list))

        total_methods = row_counts.get(_TBL_METHODDEF, 0)
        for idx_td, (full, base_name, m_start) in enumerate(raw_tds):
            if not full or full == "<Module>" or full.startswith("<"):
                continue
            m_end = raw_tds[idx_td + 1][2] if idx_td + 1 < len(raw_tds) else (total_methods + 1)
            m_list_names = [
                method_names[m]
                for m in range(m_start, min(m_end, m_start + 40))
                if m in method_names and not method_names[m].startswith("<")
            ]
            type_defs.append({
                "full_name": full,
                "base_type": base_name or None,
                "methods": m_list_names,
            })
        info["type_defs"] = type_defs

    # MemberRefs (external API calls)
    if _TBL_MEMBERREF in table_offsets:
        off = table_offsets[_TBL_MEMBERREF]
        rsz = table_row_sizes[_TBL_MEMBERREF]
        mrefs: set[str] = set()
        for i in range(1, min(row_counts[_TBL_MEMBERREF], 2048) + 1):
            p = off + (i - 1) * rsz
            if p + rsz > len(tilde):
                break
            cls_coded, p = read_idx(tilde, p, mrp_sz)
            n_idx, _ = read_idx(tilde, p, str_sz)
            mname = get_str(n_idx)
            cls_tag = cls_coded & 0x07
            cls_row = cls_coded >> 3
            parent = type_ref_names.get(cls_row, "") if cls_tag == 1 else ""
            if parent and mname and not mname.startswith("."):
                mrefs.add(f"{parent}.{mname}")
        info["member_refs"] = sorted(mrefs)

    # ImplMap (Managed [DllImport] P/Invokes!)
    if _TBL_IMPLMAP in table_offsets:
        off = table_offsets[_TBL_IMPLMAP]
        rsz = table_row_sizes[_TBL_IMPLMAP]
        mref_sz = simple_idx_sz(_TBL_MODULEREF)
        pinvokes: list[str] = []
        for i in range(1, min(row_counts[_TBL_IMPLMAP], 256) + 1):
            p = off + (i - 1) * rsz
            if p + rsz > len(tilde):
                break
            p += 2
            mf_coded, p = read_idx(tilde, p, mf_sz)
            imp_name_idx, p = read_idx(tilde, p, str_sz)
            scope_idx, _ = read_idx(tilde, p, mref_sz)
            imp_fn = get_str(imp_name_idx)
            if not imp_fn and (mf_coded & 1) == 1:
                imp_fn = method_names.get(mf_coded >> 1, "")
            dll_mod = mod_ref_names.get(scope_idx, "unmanaged.dll")
            pinvokes.append(f"{dll_mod}!{imp_fn}")
        info["pinvokes"] = sorted(set(pinvokes))

    # Assembly name & version
    if _TBL_ASSEMBLY in table_offsets and row_counts.get(_TBL_ASSEMBLY, 0) >= 1:
        p = table_offsets[_TBL_ASSEMBLY]
        if p + table_row_sizes[_TBL_ASSEMBLY] <= len(tilde):
            maj, minor, build, rev = struct.unpack_from("<HHHH", tilde, p + 4)
            p_name = p + 4 + 8 + 4 + blob_sz
            n_idx, _ = read_idx(tilde, p_name, str_sz)
            info["assembly_name"] = get_str(n_idx) or None
            info["assembly_version"] = f"{maj}.{minor}.{build}.{rev}"

    # AssemblyRefs
    if _TBL_ASSEMBLYREF in table_offsets:
        off = table_offsets[_TBL_ASSEMBLYREF]
        rsz = table_row_sizes[_TBL_ASSEMBLYREF]
        arefs: list[str] = []
        for i in range(1, min(row_counts[_TBL_ASSEMBLYREF], 64) + 1):
            p = off + (i - 1) * rsz
            if p + rsz > len(tilde):
                break
            maj, minor, build, rev = struct.unpack_from("<HHHH", tilde, p)
            n_idx, _ = read_idx(tilde, p + 12 + blob_sz, str_sz)
            aname = get_str(n_idx)
            if aname:
                arefs.append(f"{aname} ({maj}.{minor}.{build}.{rev})")
        info["assembly_refs"] = arefs

    return info


def _find_decompiler_cmd() -> list[str] | None:
    """Locate torii-otd-decompile binary in container PATH or local dotnet build."""
    env_bin = os.environ.get("TORII_OTD_DECOMPILER_BIN")
    if env_bin and os.path.isfile(env_bin):
        return [env_bin]
    which_bin = shutil.which("torii-otd-decompile")
    if which_bin:
        return [which_bin]
    repo_root = Path(__file__).resolve().parents[2]
    local_dll = repo_root / "tools" / "otd_decompiler" / "bin" / "Release" / "net9.0" / "torii-otd-decompile.dll"
    if local_dll.is_file():
        dotnet_bin = (
            shutil.which("dotnet")
            or r"C:\Users\User\AppData\Local\Microsoft\dotnet\dotnet.exe"
            or r"G:\Program Files\dotnet\dotnet.exe"
        )
        if dotnet_bin and os.path.isfile(dotnet_bin):
            return [dotnet_bin, str(local_dll)]
    for candidate in (
        repo_root / "tools" / "otd_decompiler" / "bin" / "Release" / "net9.0" / "torii-otd-decompile",
        repo_root / "tools" / "otd_decompiler" / "bin" / "Release" / "net9.0" / "torii-otd-decompile.exe",
    ):
        if candidate.is_file():
            return [str(candidate)]
    return None


async def _run_csharp_decompiler(dll_bytes: bytes, file_name: str) -> str | None:
    """Run isolated ICSharpCode.Decompiler binary on a temporary file with strict timeout."""
    cmd_prefix = _find_decompiler_cmd()
    if not cmd_prefix:
        return None

    safe_base = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(file_name or "plugin.dll"))
    if not safe_base.lower().endswith(".dll"):
        safe_base += ".dll"

    tmp_dir = tempfile.mkdtemp(prefix="torii_otd_dec_")
    tmp_dll = os.path.join(tmp_dir, safe_base)
    try:
        with open(tmp_dll, "wb") as f:
            f.write(dll_bytes)

        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_NOLOGO": "1",
            "HOME": tmp_dir,
        }
        if os.name == "nt":
            for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "DOTNET_ROOT", "USERPROFILE", "LOCALAPPDATA"):
                if os.environ.get(k):
                    clean_env[k] = os.environ[k]

        proc = await asyncio.create_subprocess_exec(
            *cmd_prefix,
            tmp_dll,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=clean_env,
        )
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=12.0)
        if proc.returncode == 0 and stdout_b:
            return stdout_b.decode("utf-8", errors="replace")
        logger.debug(
            f"torii-otd-decompile exited {proc.returncode} for {safe_base}: "
            f"{stderr_b.decode('utf-8', errors='replace')[:240]}"
        )
        return None
    except Exception as exc:
        logger.warning(f"C# decompiler invocation failed for {safe_base}: {exc}")
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _format_fallback_listing(file_name: str, sha256_full: str, meta: dict[str, Any]) -> str:
    """Build a structured forensic listing for native C/C++ DLLs or when ILSpy is unavailable."""
    lines = [
        f"// Forensic Binary Dissection: {file_name}",
        f"// SHA-256: {sha256_full}",
        f"// Architecture: {meta.get('machine')} | Managed .NET: {meta.get('is_managed_dotnet')}",
    ]
    if meta.get("assembly_name"):
        lines.append(f"// Assembly: {meta['assembly_name']} v{meta.get('assembly_version')}")
    if meta.get("sections"):
        lines.append(f"// PE Sections: {', '.join(meta['sections'])}")
    lines.append("")

    if not meta.get("is_managed_dotnet"):
        lines.append("// [NATIVE UNMANAGED PE BINARY - NO CLR/.NET BYTECODE]")
        if meta.get("native_imports"):
            lines.append("// Native PE Import Table:")
            for imp in meta["native_imports"][:160]:
                lines.append(f"//   import {imp}")
        return "\n".join(lines)

    if meta.get("assembly_refs"):
        lines.append("// Referenced Assemblies:")
        for ar in meta["assembly_refs"]:
            lines.append(f"//   {ar}")
        lines.append("")

    if meta.get("pinvokes"):
        lines.append("// Unmanaged P/Invoke [DllImport] Declarations:")
        for pv in meta["pinvokes"]:
            lines.append(f"[DllImport] extern {pv};")
        lines.append("")

    for td in meta.get("type_defs") or []:
        base_part = f" : {td['base_type']}" if td.get("base_type") else ""
        lines.append(f"public class {td['full_name']}{base_part}")
        lines.append("{")
        for m in td.get("methods") or []:
            lines.append(f"    void {m}(...);")
        lines.append("}")
        lines.append("")

    if meta.get("member_refs"):
        lines.append("// External API Calls (MemberRef):")
        for mr in meta["member_refs"][:120]:
            lines.append(f"//   {mr}")
        lines.append("")

    if meta.get("user_strings"):
        lines.append("// String Literals (#US):")
        for us in meta["user_strings"][:60]:
            lines.append(f"//   {us!r}")

    return "\n".join(lines)


async def dissect_otd_dll(dll_bytes: bytes, file_name: str = "plugin.dll") -> dict[str, Any]:
    """Perform static PE + ECMA-335 dissection, capability threat detection, and C# decompilation."""
    if not dll_bytes or len(dll_bytes) > MAX_RAW_DLL_BYTES:
        raise ValueError(f"Invalid DLL size ({len(dll_bytes)} bytes; max {MAX_RAW_DLL_BYTES})")

    sha256_full = hashlib.sha256(dll_bytes).hexdigest().lower()
    sha16 = sha256_full[:16]

    meta = _parse_pe_and_clr(dll_bytes)
    if not meta["is_valid_pe"]:
        raise ValueError("Payload is not a valid PE (.dll) binary")

    decompiled = None
    if meta["is_managed_dotnet"]:
        decompiled = await _run_csharp_decompiler(dll_bytes, file_name)

    # Enrich pipeline positions, [PluginName], and [Property] sliders from decompiled C# if present
    pipeline_positions: list[str] = []
    plugin_classes: list[dict[str, Any]] = []
    extracted_props: list[str] = []

    _OTD_POS_ENUM = {"0": "Raw", "1": "PreTransform", "2": "Transform", "3": "PostTransform"}
    decompiled_bases: dict[str, str] = {}

    if decompiled:
        for m in re.finditer(r"PipelinePosition\.(\w+)", decompiled):
            pos_val = m.group(1)
            if pos_val not in pipeline_positions:
                pipeline_positions.append(pos_val)
        for m in re.finditer(r"\[PipelinePosition\(\s*(?:\([^)]+\)\s*)?(\d+)\s*\)\]", decompiled):
            mapped_pos = _OTD_POS_ENUM.get(m.group(1), f"Stage{m.group(1)}")
            if mapped_pos not in pipeline_positions:
                pipeline_positions.append(mapped_pos)
        for m in re.finditer(r"\bPosition\b[^{;\n]{0,60}\(\s*PipelinePosition\s*\)\s*(\d+)", decompiled):
            mapped_pos = _OTD_POS_ENUM.get(m.group(1), f"Stage{m.group(1)}")
            if mapped_pos not in pipeline_positions:
                pipeline_positions.append(mapped_pos)
        for m in re.finditer(r"return\s*\(\s*PipelinePosition\s*\)\s*(\d+)\s*;", decompiled):
            mapped_pos = _OTD_POS_ENUM.get(m.group(1), f"Stage{m.group(1)}")
            if mapped_pos not in pipeline_positions:
                pipeline_positions.append(mapped_pos)
        for m in re.finditer(r'\[Property\("([^"]+)"\)', decompiled):
            pname = m.group(1).strip()
            if pname and pname not in extracted_props:
                extracted_props.append(pname)
        for m in re.finditer(r"\bclass\s+(\w+)\s*:\s*([^\r\n{]+)", decompiled):
            decompiled_bases[m.group(1).strip()] = m.group(2).strip()

    plugin_names_found: list[str] = []
    if decompiled:
        plugin_names_found = [m.group(1).strip() for m in re.finditer(r'\[PluginName\("([^"]+)"\)\]', decompiled)]

    for idx, td in enumerate(meta.get("type_defs") or []):
        short_cls = td["full_name"].rsplit(".", 1)[-1]
        bt = str(td.get("base_type") or decompiled_bases.get(short_cls) or "")
        is_otd_elem = any(
            k in bt
            for k in (
                "PipelineElement",
                "PositionedPipelineElement",
                "AsyncPositionedPipelineElement",
                "OutputMode",
                "AbsoluteOutputMode",
                "RelativeOutputMode",
                "ITool",
                "IFilter",
            )
        )
        if is_otd_elem or len(meta.get("type_defs") or []) <= 6:
            plugin_classes.append({
                "full_name": td["full_name"],
                "base_type": bt or None,
                "plugin_name": plugin_names_found[idx] if idx < len(plugin_names_found) else None,
                "methods": td.get("methods", [])[:24],
                "properties": extracted_props[:24] if (is_otd_elem or idx == 0) else [],
            })

    # Threat & capability classification
    capability_flags: list[str] = []
    suspicious_imports: list[str] = []
    threat_level = "clean"

    threat_rank = {"clean": 0, "review": 1, "suspicious": 2, "critical": 3}

    def bump_threat(lvl: str) -> None:
        nonlocal threat_level
        if threat_rank[lvl] > threat_rank[threat_level]:
            threat_level = lvl

    all_api_indicators: list[str] = (
        list(meta.get("native_imports") or [])
        + list(meta.get("pinvokes") or [])
        + list(meta.get("member_refs") or [])
        + list(meta.get("type_refs") or [])
    )

    for cap_tag, cap_severity, needles in _THREAT_RULES:
        matched_syms = [
            sym for sym in all_api_indicators if any(nd in sym.lower() for nd in needles)
        ]
        # Ignore normal mscoree!_CorDllMain in managed assemblies
        matched_syms = [s for s in matched_syms if "_cordllmain" not in s.lower()]
        if matched_syms:
            if cap_tag not in capability_flags:
                capability_flags.append(cap_tag)
            bump_threat(cap_severity)
            for s in matched_syms[:8]:
                if s not in suspicious_imports:
                    suspicious_imports.append(s)

    if not meta["is_managed_dotnet"]:
        capability_flags.append("native_unmanaged_pe")
        if threat_level == "clean":
            bump_threat("review")
    elif meta.get("pinvokes"):
        capability_flags.append("pinvoke_unmanaged")
        if threat_level == "clean":
            bump_threat("review")

    # Classify mathematical filter family from identifiers + decompiled code
    ident_corpus = " ".join(
        [file_name, meta.get("assembly_name") or ""]
        + [td["full_name"] + " " + " ".join(td.get("methods", [])) for td in (meta.get("type_defs") or [])]
        + list(meta.get("user_strings") or [])
        + extracted_props
    ).lower()
    if decompiled:
        ident_corpus += " " + decompiled[:40_000].lower()

    if any(k in ident_corpus for k in ("stopassist", "stop_assist", "stopthreshold", "overshoot", "snapstop", "braking")):
        capability_flags.append("stop_assist_math")
    if any(k in ident_corpus for k in ("predict", "extrapolat", "ballistic", "lead", "evolvedstate", "kalman", "derivatives")):
        capability_flags.append("prediction_lead_math")
    if any(k in ident_corpus for k in ("asyncpositionedpipelineelement", "resampl", "interpolat", "hpet", "spline", "hermite")):
        capability_flags.append("resampler_interpolator")
    if any(k in ident_corpus for k in ("antichatter", "chatter", "radialfollow", "smoothing", "lowpass", "butterworth", "ema")):
        capability_flags.append("smoothing_antichatter")

    # Automatic RED ("banned") cheat & prohibited stop-assist rules
    auto_ban = False
    auto_ban_reasons: list[str] = []

    def mark_auto_ban(flag_tag: str, reason: str) -> None:
        nonlocal auto_ban
        auto_ban = True
        bump_threat("critical")
        if flag_tag and flag_tag not in capability_flags:
            capability_flags.append(flag_tag)
        if reason not in auto_ban_reasons:
            auto_ban_reasons.append(reason)

    # 1. Internal assembly / TypeDef / [PluginName] / filename match against prohibited cheat & StopAssist names
    strict_identity_corpus = " ".join(
        [
            os.path.basename(file_name),
            str(meta.get("assembly_name") or ""),
        ]
        + [td["full_name"] for td in (meta.get("type_defs") or [])]
        + plugin_names_found
    ).lower()

    matched_ban_kw = next((kw for kw in _AUTO_BAN_IDENTIFIERS if kw in strict_identity_corpus), None)
    if matched_ban_kw:
        mark_auto_ban("prohibited_cheat_plugin", f"prohibited identifier '{matched_ban_kw}'")

    # 2. Behavioral RawStopAssist engine detection (catches renamed/recompiled StopAssist clones)
    if meta["is_managed_dotnet"] and (
        ("beginhold" in ident_corpus and "applyhold" in ident_corpus and "stillconfirmms" in ident_corpus)
        or ("growdelay" in ident_corpus and "beginrecovery" in ident_corpus and "stillconfirmms" in ident_corpus)
    ):
        mark_auto_ban("stop_assist_engine", "RawStopAssist hold/release cursor-freeze engine")

    # 3. External memory-reader telemetry bridge (:24050 / gosumemory / tosu / OsuMemoryDataProvider)
    strings_and_code_low = (
        " ".join(str(u) for u in (meta.get("user_strings") or [])).lower()
        + " "
        + ((decompiled or "")[:40_000].lower())
    )
    if any(
        needle in strings_and_code_low
        for needle in (
            "gosumemory",
            "osumemorydataprovider",
            "processmemorydatafinder",
            "structuredosumemoryreader",
            ":24050",
        )
    ) or re.search(r"\btosu\b", strings_and_code_low):
        mark_auto_ban("game_memory_bridge", "connects to external game memory reader (:24050/tosu/gosumemory)")

    # 4. Critical forbidden OS/network APIs inside an OTD plugin / cursor filter
    is_cursor_filter = any(
        any(
            bt_kw in str(pc.get("base_type") or "")
            for bt_kw in ("PositionedPipelineElement", "AsyncPositionedPipelineElement", "PipelineElement", "IFilter")
        )
        and not any(
            non_flt in str(pc.get("base_type") or "")
            for non_flt in ("OutputMode", "IBinding", "ITool")
        )
        for pc in plugin_classes
    )

    if meta["is_managed_dotnet"]:
        if "memory_access" in capability_flags:
            mark_auto_ban("prohibited_memory_api", "imports process memory access API")
        if "screen_capture" in capability_flags:
            mark_auto_ban("prohibited_screen_api", "imports screen/pixel capture API")
        if "hooking_engine" in capability_flags:
            mark_auto_ban("prohibited_hook_engine", "imports runtime method hooking engine")
        if "kernel_input_driver" in capability_flags:
            mark_auto_ban("prohibited_kernel_input", "imports kernel virtual mouse/keyboard injector")
        if "hardware_serial_spoofer" in capability_flags:
            mark_auto_ban("prohibited_serial_spoofer", "imports SerialPort hardware mouse spoofer")
        if is_cursor_filter:
            if "input_injection" in capability_flags:
                mark_auto_ban("prohibited_filter_input_inject", "cursor filter injects synthetic OS input")
            low_imps = " ".join(suspicious_imports).lower()
            if any(nk in low_imps for nk in ("clientwebsocket", "websockets", "tcpclient", "udpclient", "httpclient", "sockets")):
                mark_auto_ban("prohibited_filter_network", "cursor filter opens network/WebSocket connection")

    # 5. Official filter filename spoofing (e.g. fishy.moe AimAssistPlugin renamed to Reconstructor.dll)
    base_stem_low = os.path.splitext(os.path.basename(file_name or ""))[0].strip().lower()
    asm_name_low = str(meta.get("assembly_name") or "").strip().lower()
    if (
        meta["is_managed_dotnet"]
        and base_stem_low in _EXPECTED_OFFICIAL_ASSEMBLIES
        and asm_name_low
        and asm_name_low not in _EXPECTED_OFFICIAL_ASSEMBLIES[base_stem_low]
    ):
        mark_auto_ban(
            "spoofed_official_dll",
            f"spoofed filename '{os.path.basename(file_name)}' wraps foreign assembly '{meta.get('assembly_name')}'",
        )

    if not decompiled:
        decompiled = _format_fallback_listing(file_name, sha256_full, meta)

    # Human-readable concise forensic summary
    if not meta["is_managed_dotnet"]:
        summary = (
            f"Native unmanaged PE ({meta['machine']}), {len(meta.get('native_imports') or [])} native import(s)."
        )
    else:
        pos_label = "/".join(pipeline_positions) if pipeline_positions else "OTD Plugin"
        prop_label = f"{len(extracted_props)} slider/property setting(s)" if extracted_props else "0 UI properties"
        if auto_ban:
            summary = (
                f"AUTO-BANNED (RED): Managed .NET ({pos_label}, {prop_label}) - "
                f"{'; '.join(auto_ban_reasons[:3])}."
            )
        elif suspicious_imports:
            summary = (
                f"ALERT ({threat_level.upper()}): Managed .NET ({pos_label}, {prop_label}) imports external/OS APIs: "
                f"{', '.join(suspicious_imports[:4])}"
            )
        else:
            math_tags = [c for c in capability_flags if c.endswith("_math") or c in ("resampler_interpolator", "smoothing_antichatter")]
            math_desc = ", ".join(math_tags) if math_tags else "pure tablet report transform"
            summary = (
                f"Managed .NET ({pos_label}, {prop_label}) - {math_desc}. "
                "Zero game-memory, screen-capture, IPC, or input-injection API imports."
            )

    return {
        "sha256_prefix": sha16,
        "sha256_full": sha256_full,
        "file_name": os.path.basename(file_name)[:160],
        "file_size": len(dll_bytes),
        "machine": meta["machine"],
        "is_managed_dotnet": bool(meta["is_managed_dotnet"]),
        "assembly_name": meta.get("assembly_name"),
        "assembly_version": meta.get("assembly_version"),
        "pipeline_positions": pipeline_positions,
        "plugin_classes": plugin_classes[:16],
        "capability_flags": capability_flags,
        "threat_level": threat_level,
        "auto_ban": auto_ban,
        "auto_ban_reasons": auto_ban_reasons,
        "suspicious_imports": suspicious_imports[:32],
        "referenced_types": (meta.get("type_refs") or [])[:120],
        "user_strings": (meta.get("user_strings") or [])[:60],
        "summary": summary[:1000],
        "decompiled_csharp": decompiled,
    }
