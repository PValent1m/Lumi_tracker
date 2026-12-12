#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
save_sync.py
Ryujinx SaveData.bin detector, isolated .NET 8.0 (coreclr) PKLumiHex reader,
and Luminescent Platinum Pokédex / route-origin mapper for Lumi Tracker.

IMPORTANT: pywebview on Windows uses .NET Framework (netfx) via WinForms,
whereas PKLumiHex's PKHeX.Core.dll targets .NET 8.0 (coreclr). To avoid CLR
runtime collisions in the GUI process, PKHeX.Core.dll is ONLY loaded inside a
short-lived subprocess invoked with `--parse-save <path> --out <json_path>`.
"""

import argparse
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
from collections import deque

# Title IDs for Pokémon Brilliant Diamond (Luminescent Platinum base) & Shining Pearl
BDSP_TITLE_IDS = {
    0x0100000011D90000: ("Pokémon Brilliant Diamond / Luminescent Platinum", 0),
    0x010018E011D92000: ("Pokémon Shining Pearl", 1),
}

MIN_VALID_SAVE_BYTES = 100_000

# BDSP Met_Location IDs that map to split zones in ordered_locations.json
BDSP_EXACT_LOCATION_MAP = {
    195: "Oreburgh Mine B1F",
    196: "Oreburgh Mine B2F",
    219: "Great Marsh - Area 1",
    220: "Great Marsh - Area 2",
    221: "Great Marsh - Area 3",
    222: "Great Marsh - Area 4",
    223: "Great Marsh - Area 5",
    224: "Great Marsh - Area 6",
    357: "Route 204 (South)",
    358: "Route 204 (North)",
    359: "Route 205 (South)",
    361: "Route 205 (North)",
    373: "Route 210 (South)",
    374: "Route 210 (North)",
    377: "Route 211 (West)",
    378: "Route 211 (East)",
}

ORIGIN_PRIORITY = {
    "route": 5,
    "trade": 4,
    "gift": 4,
    "evolution": 3,
    "breeding": 2,
    "manual": 1,
}


def get_base_dir() -> str:
    """Return the application base directory (compatible with PyInstaller and script mode)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


def get_pklumihex_dll_path() -> str:
    """Return the expected path to PKLumiHex's PKHeX.Core.dll."""
    return os.path.join(get_base_dir(), "lib", "PKHeX.Core.dll")


def is_dll_available() -> bool:
    """Return True if PKLumiHex's PKHeX.Core.dll is bundled and readable."""
    return os.path.isfile(get_pklumihex_dll_path())


def _is_valid_save_file(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.path.getsize(path) >= MIN_VALID_SAVE_BYTES
    except OSError:
        return False


def resolve_active_save_file(path: str | None) -> str:
    """
    Resolve a configured save path (SaveData.bin in slot 0 or 1, or a Ryujinx save
    folder) to the most recently modified valid SaveData.bin slot file.
    """
    if not path or not isinstance(path, str):
        return ""

    norm = os.path.abspath(os.path.expanduser(path.strip()))
    candidates = []

    if os.path.isdir(norm):
        for slot in ("0", "1"):
            candidates.append((slot, os.path.join(norm, slot, "SaveData.bin")))
        direct = os.path.join(norm, "SaveData.bin")
        if _is_valid_save_file(direct):
            candidates.append(("direct", direct))
    else:
        parent_dir = os.path.dirname(norm)
        parent_name = os.path.basename(parent_dir)
        file_name = os.path.basename(norm).lower()
        if file_name == "savedata.bin" and parent_name in ("0", "1"):
            save_root = os.path.dirname(parent_dir)
            for slot in ("0", "1"):
                candidates.append((slot, os.path.join(save_root, slot, "SaveData.bin")))
        elif _is_valid_save_file(norm):
            return norm

    valid = []
    for slot, cand in candidates:
        if _is_valid_save_file(cand):
            try:
                st = os.stat(cand)
                valid.append((st.st_mtime_ns, 1 if slot == "0" else 0, cand))
            except OSError:
                continue

    if valid:
        valid.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return valid[0][2]

    return norm if os.path.isfile(norm) else ""


def _read_ryujinx_title_id(save_folder: str) -> int | None:
    """Read the 64-bit Switch Title ID from Ryujinx ExtraData0 or ExtraData1."""
    for name in ("ExtraData0", "ExtraData1"):
        extra_path = os.path.join(save_folder, name)
        if not os.path.isfile(extra_path):
            continue
        try:
            with open(extra_path, "rb") as f:
                header = f.read(8)
            if len(header) == 8:
                return struct.unpack("<Q", header)[0]
        except OSError:
            continue
    return None


def get_default_ryujinx_save_roots() -> list[tuple[str, str]]:
    """Return candidate Ryujinx/Ryubing save roots on Windows."""
    app_data = os.environ.get("APPDATA", os.path.expanduser("~"))
    roots = [
        ("Ryujinx", os.path.join(app_data, "Ryujinx", "bis", "user", "save")),
        ("Ryubing", os.path.join(app_data, "Ryubing", "bis", "user", "save")),
    ]
    return [(emu, root) for emu, root in roots if os.path.isdir(root)]


def detect_ryujinx_saves() -> dict:
    """Scan local Ryujinx/Ryubing save directories for Luminescent Platinum / BDSP SaveData.bin."""
    saves = []
    seen_paths = set()

    for emulator, root in get_default_ryujinx_save_roots():
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue

        for entry_name in entries:
            save_folder = os.path.join(root, entry_name)
            if not os.path.isdir(save_folder):
                continue

            title_id = _read_ryujinx_title_id(save_folder)
            if title_id is not None and title_id not in BDSP_TITLE_IDS:
                continue

            active_file = resolve_active_save_file(save_folder)
            if not active_file or not _is_valid_save_file(active_file):
                continue

            norm_active = os.path.normcase(os.path.abspath(active_file))
            if norm_active in seen_paths:
                continue
            seen_paths.add(norm_active)

            try:
                st = os.stat(active_file)
            except OSError:
                continue

            title_label, priority = BDSP_TITLE_IDS.get(
                title_id, ("Unknown BDSP-sized Save", 2)
            )
            slot = os.path.basename(os.path.dirname(active_file))
            saves.append(
                {
                    "saveId": entry_name,
                    "emulator": emulator,
                    "titleId": f"{title_id:016X}" if title_id is not None else "",
                    "titleName": title_label,
                    "priority": priority,
                    "activePath": active_file,
                    "slot": slot if slot in ("0", "1") else "",
                    "mtimeMs": int(st.st_mtime * 1000),
                    "size": int(st.st_size),
                }
            )

    saves.sort(key=lambda item: (item["priority"], -item["mtimeMs"]))
    for item in saves:
        item.pop("priority", None)

    return {
        "ok": True,
        "dllAvailable": is_dll_available(),
        "saves": saves,
        "recommendedPath": saves[0]["activePath"] if saves else "",
    }


def get_save_file_status(save_path: str | None = None) -> dict:
    """
    Lightweight file status check (no .NET subprocess) for the auto-watch poller.
    Resolves Ryujinx double-buffered slots (0/1) to the freshest SaveData.bin.
    """
    configured = (save_path or "").strip()
    if not configured:
        detected = detect_ryujinx_saves()
        configured = detected.get("recommendedPath", "")

    active_path = resolve_active_save_file(configured)
    if not active_path or not os.path.isfile(active_path):
        return {
            "ok": True,
            "exists": False,
            "dllAvailable": is_dll_available(),
            "configuredPath": configured,
            "activePath": active_path,
            "mtimeMs": 0,
            "size": 0,
        }

    try:
        st = os.stat(active_path)
        return {
            "ok": True,
            "exists": True,
            "dllAvailable": is_dll_available(),
            "configuredPath": configured,
            "activePath": active_file_norm(active_path),
            "mtimeMs": int(st.st_mtime * 1000),
            "size": int(st.st_size),
        }
    except OSError as exc:
        return {
            "ok": False,
            "exists": False,
            "dllAvailable": is_dll_available(),
            "configuredPath": configured,
            "activePath": active_path,
            "mtimeMs": 0,
            "size": 0,
            "error": str(exc),
        }


def active_file_norm(path: str) -> str:
    return os.path.abspath(path) if path else ""


def _load_json_resource(filename: str):
    path = os.path.join(get_base_dir(), filename)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _extract_child_names(evolves_into) -> list[str]:
    names = []
    if isinstance(evolves_into, list):
        for item in evolves_into:
            if isinstance(item, dict) and isinstance(item.get("pokemon"), str):
                names.append(item["pokemon"])
            elif isinstance(item, str):
                names.append(item)
    return names


def _extract_parent_names(evolves_from) -> list[str]:
    if isinstance(evolves_from, dict) and isinstance(evolves_from.get("pokemon"), str):
        return [evolves_from["pokemon"]]
    if isinstance(evolves_from, list):
        out = []
        for item in evolves_from:
            if isinstance(item, dict) and isinstance(item.get("pokemon"), str):
                out.append(item["pokemon"])
            elif isinstance(item, str):
                out.append(item)
        return out
    if isinstance(evolves_from, str) and evolves_from:
        return [evolves_from]
    return []


def _candidate_locations_for_met_id(
    met_loc_id: int, raw_loc_name: str, ordered_locations: list[str], ordered_set: set[str]
) -> list[str]:
    candidates = []

    def add_cand(loc: str):
        if loc in ordered_set and loc not in candidates:
            candidates.append(loc)

    exact = BDSP_EXACT_LOCATION_MAP.get(met_loc_id)
    if exact:
        add_cand(exact)

    clean = re.sub(r"\s*\(\d{5}\)$", "", raw_loc_name or "").strip()
    if not clean:
        return candidates

    if clean.startswith("Grand Underground"):
        add_cand("Underground")
        return candidates

    normalized_variants = [clean]
    if clean.startswith("Mount "):
        normalized_variants.append("Mt. " + clean[len("Mount ") :])
    if "Pokémon" in clean:
        normalized_variants.append(clean.replace("Pokémon", "Pokemon"))

    for norm in normalized_variants:
        add_cand(norm)
        for loc in ordered_locations:
            if (
                loc.startswith(norm + " (")
                or loc.startswith(norm + " -")
                or loc.startswith(norm + " ")
            ):
                add_cand(loc)

    return candidates


def _default_origin_for_entry(entry: dict) -> dict:
    if not entry.get("isCatchable"):
        cat = entry.get("obtainCategory")
        if cat == "evolution":
            return {"type": "evolution"}
        if cat == "breeding":
            return {"type": "breeding"}
    return {"type": "manual"}


def _pick_better_origin(current_origin: dict | None, candidate_origin: dict) -> dict:
    if not current_origin:
        return candidate_origin
    cur_prio = ORIGIN_PRIORITY.get(current_origin.get("type", "manual"), 0)
    new_prio = ORIGIN_PRIORITY.get(candidate_origin.get("type", "manual"), 0)
    if new_prio > cur_prio:
        return candidate_origin
    return current_origin


def _extract_tracker_data_from_sav(sav, zukan, daycare, GameInfo) -> dict:
    """Extract caught Pokémon names and resolved route/method origins from SAV8BSLuminescent."""
    ordered_locations = _load_json_resource("ordered_locations.json")
    ordered_set = set(ordered_locations)
    pokedex = _load_json_resource("luminescent_pokedex.json")
    encounters = _load_json_resource("luminescent_encounters.json")

    dex_by_sp_form = {}
    dex_by_sp = {}
    dex_by_name = {}
    max_dex_id = 0

    for entry in pokedex:
        sp = int(entry["dexId"])
        form = int(entry.get("formIndex", 0))
        name = entry["pokemon"]
        dex_by_sp_form[(sp, form)] = entry
        dex_by_sp.setdefault(sp, []).append(entry)
        dex_by_name[name] = entry
        if sp > max_dex_id:
            max_dex_id = sp

    enc_methods = {}
    trade_routes = {}
    gift_routes = {}
    for enc in encounters:
        mon = enc.get("pokemon")
        loc = enc.get("location")
        method = enc.get("method") or "Walking"
        if not mon or not loc:
            continue
        enc_methods.setdefault((mon, loc), [])
        if method not in enc_methods[(mon, loc)]:
            enc_methods[(mon, loc)].append(method)
        if method == "Trade" and mon not in trade_routes:
            trade_routes[mon] = loc
        if method == "Gift" and mon not in gift_routes:
            gift_routes[mon] = loc

    caught_names = set()
    origins = {}
    owned_forms_by_sp = {}
    ancestor_route_hints = {}

    # Gather all owned Pokémon (Party + Boxes + Daycare)
    owned_pkm = []
    for pk in sav.PartyData:
        if pk is not None and int(pk.Species) > 0 and not bool(pk.IsEgg):
            owned_pkm.append(pk)
    for pk in sav.BoxData:
        if pk is not None and int(pk.Species) > 0 and not bool(pk.IsEgg):
            owned_pkm.append(pk)
    if daycare is not None:
        for slot in (0, 1):
            try:
                if daycare.GetDaycareSlotOccupied(slot):
                    pk = daycare.GetSlot(slot)
                    if pk is not None and int(pk.Species) > 0 and not bool(pk.IsEgg):
                        owned_pkm.append(pk)
            except Exception:
                pass

    # Phase 1: Owned Pokémon with Met_Location / Egg_Location resolution
    for pk in owned_pkm:
        sp = int(pk.Species)
        form = int(pk.Form)
        entry = dex_by_sp_form.get((sp, form)) or dex_by_sp_form.get((sp, 0))
        if not entry:
            continue

        mon_name = entry["pokemon"]
        caught_names.add(mon_name)
        owned_forms_by_sp.setdefault(sp, set()).add(int(entry.get("formIndex", 0)))

        met_loc_id = int(getattr(pk, "Met_Location", 0))
        was_egg = bool(getattr(pk, "WasEgg", False))
        raw_loc_name = ""
        try:
            raw_loc_name = GameInfo.GetLocationName(
                False, met_loc_id, int(pk.Format), int(pk.Generation), sav.Version
            ) or ""
        except Exception:
            raw_loc_name = ""
        clean_loc = re.sub(r"\s*\(\d{5}\)$", "", raw_loc_name).strip()

        resolved_origin = None
        if met_loc_id == 30001 or "Link Trade" in clean_loc or clean_loc == "Trade":
            if mon_name in trade_routes:
                resolved_origin = {
                    "type": "route",
                    "location": trade_routes[mon_name],
                    "method": "Trade",
                }
            else:
                resolved_origin = {"type": "trade"}
        elif was_egg:
            if mon_name in gift_routes:
                resolved_origin = {
                    "type": "route",
                    "location": gift_routes[mon_name],
                    "method": "Gift",
                }
            elif not entry.get("isCatchable") and entry.get("obtainCategory") == "evolution":
                resolved_origin = {"type": "evolution"}
            else:
                resolved_origin = {"type": "breeding"}
        else:
            candidates = _candidate_locations_for_met_id(
                met_loc_id, raw_loc_name, ordered_locations, ordered_set
            )
            entry_routes = set(entry.get("routes") or [])
            matched_route = next((c for c in candidates if c in entry_routes), None)

            if matched_route:
                methods = enc_methods.get((mon_name, matched_route), ["Walking"])
                resolved_origin = {
                    "type": "route",
                    "location": matched_route,
                    "method": methods[0],
                }
            elif entry.get("evolvesFrom"):
                resolved_origin = {"type": "evolution"}
                # Propagate the original Met_Location down to the ancestor pre-evolution
                queue = deque(_extract_parent_names(entry.get("evolvesFrom")))
                visited = set()
                while queue:
                    anc_name = queue.popleft()
                    if anc_name in visited:
                        continue
                    visited.add(anc_name)
                    anc_entry = dex_by_name.get(anc_name)
                    if not anc_entry:
                        continue
                    anc_routes = set(anc_entry.get("routes") or [])
                    anc_match = next((c for c in candidates if c in anc_routes), None)
                    if anc_match and anc_name not in ancestor_route_hints:
                        anc_methods = enc_methods.get((anc_name, anc_match), ["Walking"])
                        ancestor_route_hints[anc_name] = {
                            "type": "route",
                            "location": anc_match,
                            "method": anc_methods[0],
                        }
                    for parent_name in _extract_parent_names(anc_entry.get("evolvesFrom")):
                        if parent_name not in visited:
                            queue.append(parent_name)
            elif candidates:
                resolved_origin = {
                    "type": "route",
                    "location": candidates[0],
                    "method": "Walking",
                }
            else:
                resolved_origin = _default_origin_for_entry(entry)

        origins[mon_name] = _pick_better_origin(origins.get(mon_name), resolved_origin)

    phase1_caught = set(caught_names)

    def has_caught_descendant(entry: dict) -> bool:
        queue = deque(_extract_child_names(entry.get("evolvesInto")))
        visited = set()
        while queue:
            child_name = queue.popleft()
            if child_name in visited:
                continue
            visited.add(child_name)
            if child_name in phase1_caught:
                return True
            child_entry = dex_by_name.get(child_name)
            if child_entry:
                for nxt in _extract_child_names(child_entry.get("evolvesInto")):
                    if nxt not in visited:
                        queue.append(nxt)
        return False

    # Phase 2: Zukan8bLumi caught flags (covers evolved/traded/released species)
    zukan_caught_count = 0
    sav_max_sp = min(int(getattr(sav, "MaxSpeciesID", max_dex_id)), max_dex_id)
    for sp in range(1, sav_max_sp + 1):
        try:
            is_caught = bool(zukan.GetCaught(sp))
        except Exception:
            is_caught = False
        if not is_caught:
            continue

        zukan_caught_count += 1
        entries = dex_by_sp.get(sp, [])
        if not entries:
            continue

        # Handle multi-form Zukan flags (e.g. Shellos / Gastrodon East & West Sea)
        try:
            form_count = int(zukan.GetFormCount(sp))
        except Exception:
            form_count = 0

        if form_count > 1:
            for form_idx in range(form_count):
                form_entry = dex_by_sp_form.get((sp, form_idx))
                if not form_entry:
                    continue
                try:
                    has_flag = bool(
                        zukan.GetHasFormFlag(sp, form_idx, False)
                        or zukan.GetHasFormFlag(sp, form_idx, True)
                    )
                except Exception:
                    has_flag = False
                if has_flag and form_entry["pokemon"] not in caught_names:
                    fname = form_entry["pokemon"]
                    caught_names.add(fname)
                    origins[fname] = ancestor_route_hints.get(
                        fname, _default_origin_for_entry(form_entry)
                    )

        if not owned_forms_by_sp.get(sp):
            matching_pre_evos = [e for e in entries if has_caught_descendant(e)]
            if matching_pre_evos:
                targets = matching_pre_evos
            else:
                base_entry = dex_by_sp_form.get((sp, 0)) or entries[0]
                targets = [base_entry]

            for target in targets:
                tname = target["pokemon"]
                if tname not in caught_names:
                    caught_names.add(tname)
                    origins[tname] = ancestor_route_hints.get(
                        tname, _default_origin_for_entry(target)
                    )

    dex_order = {entry["pokemon"]: idx for idx, entry in enumerate(pokedex)}
    sorted_caught = sorted(caught_names, key=lambda name: dex_order.get(name, 999999))
    route_matched_count = sum(1 for o in origins.values() if o.get("type") == "route")

    return {
        "caught": sorted_caught,
        "origins": origins,
        "stats": {
            "totalCaught": len(sorted_caught),
            "ownedMonsCount": len(owned_pkm),
            "zukanCaughtCount": zukan_caught_count,
            "routeMatchedCount": route_matched_count,
        },
    }


def _parse_save_direct(save_path: str) -> dict:
    """Load PKLumiHex PKHeX.Core.dll in coreclr (worker process only) and parse SaveData.bin."""
    active_path = resolve_active_save_file(save_path)
    if not active_path or not os.path.isfile(active_path):
        return {"ok": False, "error": f"Save file not found: {save_path}"}

    dll_path = get_pklumihex_dll_path()
    if not os.path.isfile(dll_path):
        return {"ok": False, "error": f"PKHeX.Core.dll not found at: {dll_path}"}

    try:
        from pythonnet import load

        load("coreclr")
        import clr

        dll_dir = os.path.dirname(dll_path)
        if dll_dir not in sys.path:
            sys.path.append(dll_dir)
        clr.AddReference("PKHeX.Core")

        import System
        from System.Reflection import BindingFlags
        from PKHeX.Core import GameInfo, SaveUtil
    except Exception as exc:
        return {"ok": False, "error": f"Failed to initialize .NET 8.0 / PKHeX.Core: {exc}"}

    raw_bytes = None
    sav = None
    last_err = ""
    for attempt in range(3):
        try:
            with open(active_path, "rb") as f:
                raw_bytes = f.read()
            if len(raw_bytes) < MIN_VALID_SAVE_BYTES:
                raise ValueError(f"Save file too small ({len(raw_bytes)} bytes)")
            net_bytes = System.Array[System.Byte](raw_bytes)
            sav = SaveUtil.GetVariantSAV(net_bytes)
            if sav is None:
                raise ValueError("Unrecognized or corrupted SaveData.bin format")
            break
        except Exception as exc:
            last_err = str(exc)
            sav = None
            if attempt < 2:
                time.sleep(0.15)

    if sav is None:
        return {"ok": False, "error": f"Failed to read save file: {last_err}"}

    sav_type = sav.GetType()
    sav_type_name = str(sav_type.Name)
    if "SAV8BS" not in sav_type_name:
        return {
            "ok": False,
            "error": f"Unsupported save type '{sav_type_name}'. Expected Luminescent Platinum / BDSP (SAV8BSLuminescent).",
        }

    # SAV8BSLuminescent shadows SAV8BS.Zukan with `new Zukan8bLumi Zukan`.
    # Retrieve via DeclaredOnly reflection so we never hit vanilla Zukan8b offsets.
    z_prop = sav_type.GetProperty(
        "Zukan", BindingFlags.Public | BindingFlags.Instance | BindingFlags.DeclaredOnly
    )
    zukan = z_prop.GetValue(sav) if z_prop is not None else sav.Zukan

    dc_prop = sav_type.GetProperty(
        "Daycare", BindingFlags.Public | BindingFlags.Instance | BindingFlags.DeclaredOnly
    )
    daycare = dc_prop.GetValue(sav) if dc_prop is not None else getattr(sav, "Daycare", None)

    extracted = _extract_tracker_data_from_sav(sav, zukan, daycare, GameInfo)
    st = os.stat(active_path)
    play_time = str(getattr(sav, "PlayTimeString", "") or "").replace("\u02d0", ":")

    return {
        "ok": True,
        "saveType": sav_type_name,
        "trainerName": str(getattr(sav, "OT", "") or ""),
        "playTime": play_time,
        "activePath": active_path,
        "mtimeMs": int(st.st_mtime * 1000),
        "size": int(st.st_size),
        **extracted,
    }


def parse_save_via_worker(save_path: str | None = None) -> dict:
    """
    Parse SaveData.bin in an isolated child process so coreclr never collides with
    pywebview's WinForms .NET Framework runtime in the main GUI process.
    """
    configured = (save_path or "").strip()
    if not configured:
        detected = detect_ryujinx_saves()
        configured = detected.get("recommendedPath", "")

    if not configured:
        return {
            "ok": False,
            "error": "No SaveData.bin path configured or detected in Ryujinx.",
        }

    active_path = resolve_active_save_file(configured)
    if not active_path or not os.path.isfile(active_path):
        return {
            "ok": False,
            "error": f"SaveData.bin not found: {active_path or configured}",
        }

    if not is_dll_available():
        return {
            "ok": False,
            "error": f"PKHeX.Core.dll not found at: {get_pklumihex_dll_path()}",
        }

    tmp_file = tempfile.NamedTemporaryFile(
        prefix="lumi_sync_", suffix=".json", delete=False
    )
    tmp_out = tmp_file.name
    tmp_file.close()

    try:
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--parse-save", active_path, "--out", tmp_out]
        else:
            cmd = [
                sys.executable,
                os.path.abspath(__file__),
                "--parse-save",
                active_path,
                "--out",
                tmp_out,
            ]

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=creation_flags,
        )

        if os.path.isfile(tmp_out) and os.path.getsize(tmp_out) > 0:
            with open(tmp_out, "r", encoding="utf-8") as f:
                result = json.load(f)
            if isinstance(result, dict):
                result.setdefault("configuredPath", configured)
                result.setdefault("activePath", active_path)
                return result

        err_msg = (proc.stderr or proc.stdout or f"Worker exited with code {proc.returncode}").strip()
        return {"ok": False, "error": err_msg}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Save parser worker timed out after 30s."}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to execute save parser worker: {exc}"}
    finally:
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except OSError:
            pass


def main_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lumi Tracker Save Sync Worker")
    parser.add_argument("--parse-save", required=True, help="Path to SaveData.bin")
    parser.add_argument("--out", help="Output JSON path (prints to stdout if omitted)")
    args, _ = parser.parse_known_args(argv)

    result = _parse_save_direct(args.parse_save)
    serialized = json.dumps(result, ensure_ascii=False)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(serialized)
    else:
        print(serialized)

    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main_cli())
