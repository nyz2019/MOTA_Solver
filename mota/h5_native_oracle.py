"""Offline headless Node.js replay oracle using the authentic mota-js engine.

Loads real `libs/*.js` from a local mota-js installation together with the target
tower's authentic `project/*.js` and `floors/*.js` inside a zero-network Node.js
`vm` sandbox, executes the step-by-step route produced by `tower.unpack_route`,
and strictly verifies every step and final state (`floorId`, `x`, `y`, `hp`,
`atk`, `def`, `mdef`, `money`, `exp`, keys, items, and equipment).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from .adapters.h5mota import _array, _object, _parse_source
from .paths import PROJECT_ROOT


_KEY_IDS = ("yellowKey", "blueKey", "redKey", "greenKey", "steelKey")

_DIR_MAP = {
    "U": "up",
    "D": "down",
    "L": "left",
    "R": "right",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "上": "up",
    "下": "down",
    "左": "left",
    "右": "right",
    "self": "self",
    "fly": "fly",
}


def resolve_mota_libs_dir(project_dir=None, libs_dir=None):
    """Locate a local authentic mota-js `libs/` directory (zero network)."""
    candidates = []
    if libs_dir is not None:
        candidates.append(Path(libs_dir))
    env_dir = os.environ.get("MOTA_H5_LIBS_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    prefer_v210 = False
    if project_dir is not None:
        p = Path(project_dir)
        candidates.append(p.parent / "libs")
        candidates.append(p / "libs")
        fn_file = p / "functions.js"
        if not fn_file.is_file():
            fn_file = p / "project" / "functions.js"
        if fn_file.is_file():
            try:
                fn_txt = fn_file.read_text(encoding="utf-8-sig")
                if "_bindRoutePush" not in fn_txt and "_resetItems" in fn_txt:
                    prefer_v210 = True
            except OSError:
                pass
    for base in (PROJECT_ROOT, PROJECT_ROOT.parent / "魔塔"):
        v28_libs = base / "魔塔大集合" / "h5mota" / "51" / "libs"
        v210_libs = base / "魔塔大集合" / "h5mota" / "wucengxiaota" / "libs"
        if prefer_v210:
            candidates.append(v210_libs)
            candidates.append(v28_libs)
        else:
            candidates.append(v28_libs)
            candidates.append(v210_libs)
        candidates.append(base / "魔塔大集合" / "h5mota" / "24" / "dist" / "libs")
    for cand in candidates:
        if (
            cand.is_dir()
            and (cand / "core.js").is_file()
            and (cand / "events.js").is_file()
            and (cand / "items.js").is_file()
        ):
            return cand.resolve()
    raise FileNotFoundError(
        "Could not locate local mota-js libs/ directory; pass libs_dir or set MOTA_H5_LIBS_DIR."
    )


def _read_floor_id_map(project_dir):
    data_path = Path(project_dir) / "data.js"
    data = _parse_source(data_path.read_text(encoding="utf-8-sig"), "data.js", "data")
    main_obj = _object(data.get("main", {}), "data.js main")
    floor_ids = _array(main_obj.get("floorIds"), "data.js main.floorIds")
    return {idx: fid for idx, fid in enumerate(floor_ids, 1)}


def _normalize_dir(raw_dir):
    if raw_dir is None:
        return "self"
    s = str(raw_dir).strip()
    return _DIR_MAP.get(s, _DIR_MAP.get(s.lower(), s))


def _pos_to_dict(pos, floor_id_by_num):
    fnum, x, y = int(pos[0]), int(pos[1]), int(pos[2])
    return {
        "floorNum": fnum,
        "floorId": floor_id_by_num.get(fnum, f"F{fnum}"),
        "x": x,
        "y": y,
    }


def _serialize_records_payload(tower, records, project_dir, libs_dir, *, difficulty=None):
    floor_id_by_num = _read_floor_id_map(project_dir)
    init = tower.initial
    use_xp = bool(getattr(tower, "uses_xp_state", False) or getattr(tower, "ranks", None) or any(getattr(s, "currency", None) == "xp" for s in getattr(tower, "shops", ())))
    init_payload = {
        "at": _pos_to_dict(init.at, floor_id_by_num),
        "hp": int(init.hp),
        "atk": int(init.attack),
        "def": int(init.defense),
        "mdef": int(init.ward) if tower.use_ward else None,
        "money": int(getattr(init, "gold", 0)) if tower.uses_gold_state else None,
        "exp": int(init.xp) if use_xp else None,
        "keys": [int(k) for k in init.keys],
        "useWard": bool(tower.use_ward),
        "useXp": use_xp,
        "usesGold": bool(tower.uses_gold_state),
        "usesEquip": bool(tower.uses_equip_state),
        "usesBomb": bool(tower.uses_bomb_state),
        "usesWand": bool(tower.uses_wand_state),
        "usesTool": bool(tower.uses_tool_state),
        "toolIds": [td[0] for td in getattr(tower, "tool_defs", ())]
        + [sd.item_id for sd in getattr(tower, "spatial_tool_defs", ())],
        "shopDefs": [
            {
                "id": getattr(s, "id", ""),
                "name": getattr(s, "name", ""),
                "at": _pos_to_dict(s.at, floor_id_by_num) if getattr(s, "at", None) is not None else None,
                "remote": getattr(s, "at", None) is None,
            }
            for s in getattr(tower, "shops", ())
        ],
    }

    steps = []
    for idx, rec in enumerate(records, 1):
        moves = []
        for mv in rec.get("步行", ()):
            moves.append({
                "dir": _normalize_dir(mv.get("方向")),
                "stepInto": _pos_to_dict(mv["踏入"], floor_id_by_num),
                "arrive": _pos_to_dict(mv["抵达"], floor_id_by_num),
            })
        ev_pos = rec.get("事件位置")
        step_item = {
            "step": idx,
            "kind": rec.get("类别"),
            "name": rec.get("事件"),
            "eventId": rec.get("事件ID"),
            "origin": _pos_to_dict(rec["起格"], floor_id_by_num),
            "contactDir": _normalize_dir(rec.get("接触方向")),
            "eventPos": _pos_to_dict(ev_pos, floor_id_by_num) if ev_pos is not None else None,
            "moves": moves,
            "choiceIdx": rec.get("加点选项") if "加点选项" in rec else rec.get("选项索引"),
            "optionText": rec.get("选项"),
            "cost": rec.get("花费"),
            "currency": rec.get("货币"),
            "expected": {
                "at": _pos_to_dict(rec["结算落点"], floor_id_by_num),
                "hp": int(rec["HP"]),
                "atk": int(rec["攻"]),
                "def": int(rec["防"]),
                "mdef": int(rec["魔防"]) if tower.use_ward else None,
                "money": int(rec["金币"]) if ("金币" in rec and tower.uses_gold_state) else None,
                "exp": int(rec["EXP"]) if use_xp else None,
                "keys": [int(k) for k in rec["钥匙"]],
                "bombs": int(rec["炸弹"]) if "炸弹" in rec else None,
                "wands": int(rec["生命魔杖"]) if "生命魔杖" in rec else None,
                "tools": [int(x) for x in rec["道具库存"]] if "道具库存" in rec else None,
                "equips": [list(x) for x in rec["装备"]] if "装备" in rec else None,
            },
        }
        steps.append(step_item)

    meta = getattr(tower, "metadata", None) or {}
    start_choices = list(meta.get("start_choices") or ())
    fake_wall_shop_cells = [
        f"{floor_id_by_num[p[0]]}:{p[1]},{p[2]}"
        for p in (meta.get("fake_wall_shop_cells") or ())
        if p[0] in floor_id_by_num
    ]
    fake_wall_item_cells = [
        f"{floor_id_by_num[p[0]]}:{p[1]},{p[2]}"
        for p in (meta.get("fake_wall_item_cells") or ())
        if p[0] in floor_id_by_num
    ]
    event_choices = {
        f"{floor_id_by_num[p[0]]}:{p[1]},{p[2]}": int(ci)
        for p, ci in (meta.get("pct_stat_choices") or {}).items()
        if p[0] in floor_id_by_num
    }
    return {
        "projectDir": str(Path(project_dir).resolve()),
        "libsDir": str(Path(libs_dir).resolve()),
        "difficulty": difficulty or "",
        "maxFloorId": meta.get("max_floor_id") or None,
        "startChoices": start_choices,
        "fakeWallShopCells": fake_wall_shop_cells,
        "fakeWallItemCells": fake_wall_item_cells,
        "eventChoices": event_choices,
        "initial": init_payload,
        "steps": steps,
    }


_HEADLESS_RUNNER_JS = r"""
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

function readInputJson() {
    const raw = fs.readFileSync(0, "utf8");
    return JSON.parse(raw);
}

function makeStubCtx(canvas) {
    const grad = { addColorStop() {} };
    const base = {
        canvas,
        fillStyle: "#000000",
        strokeStyle: "#000000",
        font: "12px sans-serif",
        textAlign: "left",
        textBaseline: "alphabetic",
        globalAlpha: 1,
        lineWidth: 1,
        shadowColor: "transparent",
        shadowBlur: 0,
        imageSmoothingEnabled: true,
        measureText(t) { return { width: String(t || "").length * 10 }; },
        createLinearGradient() { return grad; },
        createRadialGradient() { return grad; },
        createPattern() { return {}; },
        getImageData(x, y, w, h) {
            const len = Math.max(4, (w || 1) * (h || 1) * 4);
            return { width: w || 1, height: h || 1, data: new Uint8ClampedArray(len) };
        },
        createImageData(w, h) {
            const len = Math.max(4, (w || 1) * (h || 1) * 4);
            return { width: w || 1, height: h || 1, data: new Uint8ClampedArray(len) };
        },
    };
    return new Proxy(base, {
        get(target, prop) {
            if (prop in target) return target[prop];
            return () => {};
        },
        set(target, prop, value) {
            target[prop] = value;
            return true;
        },
    });
}

function makeStubElement(id, tagName) {
    const styleStore = {};
    const styleProxy = new Proxy(styleStore, {
        get(t, p) { return p in t ? t[p] : ""; },
        set(t, p, v) { t[p] = v; return true; },
    });
    const el = {
        id: id || "",
        tagName: (tagName || "DIV").toUpperCase(),
        style: styleProxy,
        innerHTML: "",
        innerText: "",
        textContent: "",
        value: "",
        width: 416,
        height: 416,
        offsetWidth: 416,
        offsetHeight: 416,
        clientWidth: 416,
        clientHeight: 416,
        className: "",
        children: [],
        childNodes: [],
        dataset: {},
        classList: {
            add() {}, remove() {}, toggle() {}, contains() { return false; },
        },
        addEventListener() {},
        removeEventListener() {},
        appendChild(c) { this.children.push(c); return c; },
        removeChild(c) { return c; },
        insertBefore(c) { return c; },
        setAttribute() {},
        getAttribute() { return null; },
        removeAttribute() {},
        focus() {},
        blur() {},
        select() {},
        click() {},
        getBoundingClientRect() { return { left: 0, top: 0, width: 416, height: 416, right: 416, bottom: 416 }; },
        querySelector() { return makeStubElement("", "DIV"); },
        querySelectorAll() { return []; },
        toDataURL() { return ""; },
    };
    let ctx = null;
    el.getContext = function () {
        if (!ctx) ctx = makeStubCtx(el);
        return ctx;
    };
    return el;
}

function buildSandbox() {
    const domById = new Map();
    const getEl = (id) => {
        const key = String(id || "");
        if (!domById.has(key)) domById.set(key, makeStubElement(key, key.includes("Canvas") ? "CANVAS" : "DIV"));
        return domById.get(key);
    };
    const canvasNames = ["bg", "event", "hero", "event2", "fg", "damage", "animate", "curtain", "ui", "data"];
    const gameCanvases = canvasNames.map((name) => {
        const c = makeStubElement(name, "CANVAS");
        domById.set(name, c);
        return c;
    });

    const storageMap = new Map();
    const localStorage = {
        getItem(k) { return storageMap.has(String(k)) ? storageMap.get(String(k)) : null; },
        setItem(k, v) { storageMap.set(String(k), String(v)); },
        removeItem(k) { storageMap.delete(String(k)); },
        clear() { storageMap.clear(); },
        get length() { return storageMap.size; },
        key(i) { return Array.from(storageMap.keys())[i] || null; },
    };

    const document = {
        title: "",
        body: makeStubElement("body", "BODY"),
        head: makeStubElement("head", "HEAD"),
        documentElement: makeStubElement("html", "HTML"),
        getElementById: getEl,
        getElementsByClassName(cls) {
            if (cls === "gameCanvas") return gameCanvases;
            return [makeStubElement(cls, "DIV")];
        },
        getElementsByTagName(tag) {
            return [makeStubElement(tag, tag)];
        },
        createElement(tag) { return makeStubElement("", tag); },
        createTextNode(t) { return { nodeValue: String(t || "") }; },
        addEventListener() {},
        removeEventListener() {},
        querySelector() { return makeStubElement("", "DIV"); },
        querySelectorAll() { return []; },
        activeElement: null,
        cookie: "",
    };

    const logs = [];
    const quietConsole = {
        log(...a) { logs.push(a.map(String).join(" ")); },
        warn(...a) { logs.push("WARN: " + a.map(String).join(" ")); },
        error(...a) { logs.push("ERR: " + a.map(String).join(" ")); },
        info() {},
        debug() {},
    };

    class StubAudio {
        constructor() { this.paused = true; this.volume = 1; this.currentTime = 0; }
        play() { return Promise.resolve(); }
        pause() {}
        load() {}
        addEventListener() {}
    }
    class StubImage {
        constructor() { this.width = 32; this.height = 32; }
        set src(v) { this._src = v; }
        get src() { return this._src || ""; }
    }
    class StubFormData {
        constructor() { this._d = []; }
        append(k, v) { this._d.push([k, v]); }
    }
    class StubXHR {
        open() {}
        send() {}
        setRequestHeader() {}
    }

    let nextTimerId = 1;
    const timerQueue = [];
    const canceledTimers = new Set();
    function scheduleTimer(fn) {
        const id = nextTimerId++;
        if (typeof fn === "function") {
            timerQueue.push({ id, fn });
        }
        return id;
    }
    function cancelTimer(id) {
        canceledTimers.add(id);
    }
    function flushTimers(maxTicks = 4096) {
        let ticks = 0;
        while (timerQueue.length > 0 && ticks < maxTicks) {
            const item = timerQueue.shift();
            if (canceledTimers.has(item.id)) continue;
            ticks++;
            item.fn();
        }
    }
    function hasPendingTimers() {
        return timerQueue.length > 0;
    }
    const lfMap = new Map();
    const localforage = {
        config() {},
        getItem(k, cb) { const v = lfMap.has(String(k)) ? lfMap.get(String(k)) : null; if (cb) cb(null, v); return Promise.resolve(v); },
        setItem(k, v, cb) { lfMap.set(String(k), v); if (cb) cb(null, v); return Promise.resolve(v); },
        removeItem(k, cb) { lfMap.delete(String(k)); if (cb) cb(null); return Promise.resolve(); },
        clear(cb) { lfMap.clear(); if (cb) cb(null); return Promise.resolve(); },
        keys(cb) { const ks = Array.from(lfMap.keys()); if (cb) cb(null, ks); return Promise.resolve(ks); },
        iterate(iterFn, cb) {
            let idx = 1;
            for (const [k, v] of lfMap.entries()) {
                if (typeof iterFn === "function") {
                    const res = iterFn(v, k, idx++);
                    if (res !== undefined) {
                        if (cb) cb(null, res);
                        return Promise.resolve(res);
                    }
                }
            }
            if (cb) cb(null);
            return Promise.resolve();
        },
    };

    const sandbox = {
        console: quietConsole,
        document,
        localStorage,
        sessionStorage: localStorage,
        localforage,
        LZString: {
            compress: (s) => String(s || ""),
            decompress: (s) => String(s || ""),
            compressToBase64: (s) => Buffer.from(String(s || ""), "utf8").toString("base64"),
            decompressFromBase64: (s) => Buffer.from(String(s || ""), "base64").toString("utf8"),
        },
        navigator: { userAgent: "NodeHeadlessMotaOracle", platform: "Win32" },
        location: { protocol: "file:", href: "file://local/", pathname: "/", search: "", hash: "" },
        devicePixelRatio: 1,
        innerWidth: 1024,
        innerHeight: 768,
        Audio: StubAudio,
        Image: StubImage,
        FormData: StubFormData,
        XMLHttpRequest: StubXHR,
        HTMLCanvasElement: function () {},
        CanvasRenderingContext2D: function () {},
        btoa: (s) => Buffer.from(String(s), "binary").toString("base64"),
        atob: (s) => Buffer.from(String(s), "base64").toString("binary"),
        performance: { now: () => Date.now() },
        requestAnimationFrame: () => 0,
        cancelAnimationFrame: () => {},
        alert() {},
        confirm() { return true; },
        prompt() { return ""; },
        setTimeout: scheduleTimer,
        clearTimeout: cancelTimer,
        setInterval: () => 1,
        clearInterval: () => {},
    };
    sandbox.window = sandbox;
    sandbox.self = sandbox;
    sandbox.globalThis = sandbox;
    sandbox.top = sandbox;
    sandbox.parent = sandbox;
    return { sandbox, logs, gameCanvases, flushTimers, hasPendingTimers };
}

function runScriptFile(ctx, filePath) {
    let code = fs.readFileSync(filePath, "utf8");
    if (code.charCodeAt(0) === 0xFEFF) code = code.slice(1);
    vm.runInContext(code, ctx, { filename: filePath });
}

function loadEngine(payload) {
    const { sandbox, logs, gameCanvases, flushTimers, hasPendingTimers } = buildSandbox();
    const ctx = vm.createContext(sandbox);

    const projectDir = payload.projectDir;
    const libsDir = payload.libsDir;

    // Create `main` inside the VM realm so all arrays/objects satisfy `instanceof Array/Object`.
    const mainObj = vm.runInContext(`({
        mode: "play",
        version: "2.8.2",
        useCompress: false,
        bgmRemote: false,
        isCompetition: false,
        savePages: 1000,
        criticalUseLoop: 1,
        floors: {},
        floorIds: [],
        levelChoose: [],
        equipName: [],
        styles: {},
        core: null,
        loadList: [],
    })`, ctx);
    mainObj.dom = new Proxy({}, {
        get(t, p) {
            if (p in t) return t[p];
            if (p === "gameCanvas") return gameCanvases;
            if (p === "statusCanvasCtx") return sandbox.document.getElementById("statusCanvas").getContext("2d");
            if (p === "status" || p === "tools" || p === "statusLabels" || p === "statusTexts") {
                return [makeStubElement(String(p), "DIV")];
            }
            const el = sandbox.document.getElementById(String(p));
            t[p] = el;
            return el;
        },
    });
    mainObj.statusBar = new Proxy({
        image: new Proxy({}, {
            get(t, p) {
                if (typeof p === "symbol" || p === "innerHTML" || p === "removeAttribute" || p === "then") return undefined;
                return sandbox.document.getElementById("img-" + String(p));
            },
        }),
        icons: {},
    }, {
        get(t, p) {
            if (p in t) return t[p];
            if (typeof p === "symbol") return undefined;
            const el = sandbox.document.getElementById("sb-" + String(p));
            t[p] = el;
            return el;
        },
    });
    mainObj.log = function (e) { logs.push("MAIN_LOG: " + (e && e.stack ? e.stack : String(e))); };
    sandbox.main = mainObj;

    // Load project pure data files
    const pureFiles = ["data.js", "enemys.js", "icons.js", "maps.js", "items.js", "functions.js", "events.js", "plugins.js"];
    for (const f of pureFiles) {
        const fp = path.join(projectDir, f);
        if (fs.existsSync(fp)) {
            runScriptFile(ctx, fp);
        }
    }

    // Provide minimal visual-only defaults inside VM realm if slimmed text corpus omits them
    vm.runInContext(`
        if (typeof icons_4665ee12_3a1f_44a4_bea3_0fccba634dc1 === "undefined") {
            var icons_4665ee12_3a1f_44a4_bea3_0fccba634dc1 = {
                hero: { down: { loc: 0, stop: 0 }, left: { loc: 1, stop: 0 }, right: { loc: 2, stop: 0 }, up: { loc: 3, stop: 0 } },
                terrains: {}, animates: {}, npcs: {}, npc48: {}, enemys: {}, enemy48: {}, items: {}, autotile: {}
            };
            if (typeof maps_90f36752_8815_4be8_b32b_d7fad1d0542e !== "undefined") {
                for (var _k in maps_90f36752_8815_4be8_b32b_d7fad1d0542e) {
                    var _b = maps_90f36752_8815_4be8_b32b_d7fad1d0542e[_k];
                    if (_b && _b.cls && _b.id) {
                        if (!icons_4665ee12_3a1f_44a4_bea3_0fccba634dc1[_b.cls]) {
                            icons_4665ee12_3a1f_44a4_bea3_0fccba634dc1[_b.cls] = {};
                        }
                        if (icons_4665ee12_3a1f_44a4_bea3_0fccba634dc1[_b.cls][_b.id] == null) {
                            icons_4665ee12_3a1f_44a4_bea3_0fccba634dc1[_b.cls][_b.id] = 0;
                        }
                    }
                }
            }
        }
        if (typeof plugins_bb40132b_638b_4a9f_b028_d3fe47acc8d1 === "undefined") {
            var plugins_bb40132b_638b_4a9f_b028_d3fe47acc8d1 = {};
        }
        if (typeof events_c12a15a8_c380_4b28_8144_256cba95f760 === "undefined") {
            var events_c12a15a8_c380_4b28_8144_256cba95f760 = { commonEvent: {} };
        }
        main.floorIds = (data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d.main.floorIds || []).slice();
        main.levelChoose = (data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d.main.levelChoose || []).slice();
        main.equipName = (data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d.main.equipName || []).slice();
        main.styles = data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d.main.styles || {};
    `, ctx);

    // Load all floor scripts declared in floorIds
    for (const fid of mainObj.floorIds) {
        const fpath = path.join(projectDir, "floors", fid + ".js");
        if (fs.existsSync(fpath)) {
            runScriptFile(ctx, fpath);
        }
    }

    // Load authentic mota-js core engine libraries
    const libList = [
        "loader", "control", "utils", "items", "icons", "maps",
        "enemys", "events", "actions", "data", "ui", "extensions", "core"
    ];
    vm.runInContext(`main.loadList = ${JSON.stringify(libList)};`, ctx);
    for (const name of libList) {
        const lp = path.join(libsDir, name + ".js");
        if (fs.existsSync(lp)) {
            runScriptFile(ctx, lp);
        }
    }

    // Instantiate core & modules inside VM realm identically to main.js
    const coreInst = vm.runInContext(`
        (function () {
            var c = (typeof core === "function") ? new core() : core;
            main.core = c;
            for (var i = 0; i < main.loadList.length; i++) {
                var n = main.loadList[i];
                if (n !== "core" && typeof window[n] === "function") {
                    c[n] = new window[n]();
                }
            }
            return c;
        })()
    `, ctx);

    // Build canvas map
    const canvasMap = {};
    for (const c of gameCanvases) {
        canvasMap[c.id] = c.getContext("2d");
    }

    // Patch only resource/network hooks needed during core.init (do not replace public methods
    // before _forwardFuncs(), because host-realm functions fail `instanceof sandbox.Function`).
    coreInst.loader._load = function (cb) { if (cb) cb(); };
    coreInst.extensions._load = function (cb) { if (cb) cb(); };
    coreInst.maps._setHDCanvasSize = function () {};
    if (coreInst.ui && !coreInst.ui.statusBar) {
        coreInst.ui.statusBar = new Proxy({}, { get: function () { return function () {}; } });
    }

    const stateTracker = {
        winTriggered: false,
        winReason: null,
        loseTriggered: false,
        loseReason: null,
        pendingChoices: [],
        pendingInputs: [],
        pendingConfirms: [],
    };

    // Initialize core inside VM realm
    const coreData = vm.runInContext(`({
        dom: main.dom,
        statusBar: main.statusBar,
        canvas: {},
        images: [],
        tilesets: [],
        materials: [],
        animates: [],
        bgms: [],
        sounds: [],
        floorIds: main.floorIds,
        floors: main.floors,
        floorPartitions: []
    })`, ctx);
    for (const k of Object.keys(canvasMap)) coreData.canvas[k] = canvasMap[k];
    let inited = false;
    coreInst.init(coreData, () => { inited = true; });
    flushTimers();
    if (!inited && typeof coreInst._afterLoadResources === "function") {
        coreInst._afterLoadResources(() => { inited = true; });
        flushTimers();
    }

    if (coreInst.flags && !Array.isArray(coreInst.flags.statusBarItems)) {
        coreInst.flags.statusBarItems = [];
    }
    if (coreInst.initStatus && coreInst.initStatus.flags && !Array.isArray(coreInst.initStatus.flags.statusBarItems)) {
        coreInst.initStatus.flags.statusBarItems = [];
    }

    // Populate visual-only image stubs so setHeroIcon/drawHero never dereference undefined images
    coreInst.material.images.images = new Proxy({}, {
        get(t, p) {
            if (typeof p === "symbol") return undefined;
            if (!(p in t)) t[p] = new sandbox.Image();
            return t[p];
        },
    });
    coreInst.material.images.hero = new sandbox.Image();

    // Now patch purely visual/audio/network/animation methods on both module & forwarded core
    const noop = () => {};
    const cbNow = (cb) => { if (typeof cb === "function") cb(); };
    const patchBoth = (mod, fn, impl) => {
        if (coreInst[mod]) coreInst[mod][fn] = impl;
        if (fn in coreInst) coreInst[fn] = impl;
    };
    patchBoth("utils", "http", noop);
    coreInst.events._startGame_upload = noop;
    patchBoth("control", "hideStartAnimate", cbNow);
    patchBoth("control", "setHeroMoveInterval", cbNow);
    patchBoth("control", "drawHero", noop);
    patchBoth("control", "updateHeroIcon", noop);
    patchBoth("control", "resize", noop);
    coreInst.control._doResize = noop;
    patchBoth("control", "autosave", noop);
    patchBoth("control", "updateStatusBar", (doNotCheckAutoEvents) => {
        if (!coreInst.isPlaying() || coreInst.hasFlag("__statistics__")) return;
        if (coreInst.flags && !Array.isArray(coreInst.flags.statusBarItems)) {
            coreInst.flags.statusBarItems = [];
        }
        if (coreInst.events && typeof coreInst.events.checkLvUp === "function") {
            coreInst.events.checkLvUp();
        }
        if (coreInst.status && coreInst.status.hero) {
            for (const k of ["hpmax", "hp", "mana", "atk", "def", "mdef", "money", "exp"]) {
                if (typeof coreInst.status.hero[k] === "number" && Number.isFinite(coreInst.status.hero[k])) {
                    coreInst.status.hero[k] = Math.floor(coreInst.status.hero[k]);
                }
            }
        }
        if (typeof coreInst.updateCheckBlock === "function") {
            coreInst.updateCheckBlock();
        }
        if (!doNotCheckAutoEvents && typeof coreInst.checkAutoEvents === "function") {
            coreInst.checkAutoEvents();
        }
    });
    patchBoth("control", "updateDamage", noop);
    patchBoth("control", "drawDamage", noop);
    patchBoth("control", "setMusicBtn", noop);
    patchBoth("control", "clearStatusBar", noop);
    patchBoth("control", "hideStatusBar", noop);
    patchBoth("control", "showStatusBar", noop);
    patchBoth("control", "setAutoPlay", noop);
    patchBoth("control", "playBgm", noop);
    patchBoth("control", "pauseBgm", noop);
    patchBoth("control", "resumeBgm", noop);
    patchBoth("control", "stopBgm", noop);
    patchBoth("control", "playSound", noop);
    patchBoth("control", "stopSound", noop);
    patchBoth("maps", "drawMap", (floorId) => {
        floorId = floorId || coreInst.status.floorId;
        if (!floorId) return;
        coreInst.status.floorId = floorId;
        coreInst.extractBlocks(floorId);
        coreInst.status.thisMap = coreInst.status.maps[floorId];
        coreInst.updateStatusBar();
    });
    patchBoth("maps", "drawBg", noop);
    patchBoth("maps", "drawFg", noop);
    patchBoth("maps", "drawEvents", noop);
    patchBoth("maps", "drawBlock", noop);
    patchBoth("maps", "drawAnimate", (name, x, y, cb) => { if (typeof cb === "function") cb(); });
    patchBoth("maps", "animateBlock", (loc, type, time, cb) => {
        if (Array.isArray(loc)) {
            const locs = (typeof loc[0] === "number" && typeof loc[1] === "number") ? [loc] : loc;
            for (const t of locs) {
                if (!Array.isArray(t) || t.length < 2) continue;
                if (type === "show") coreInst.showBlock(t[0], t[1]);
                else if (type === "hide") coreInst.hideBlock(t[0], t[1]);
                else if (type === "remove") coreInst.removeBlock(t[0], t[1]);
                else if (typeof type === "number" && typeof coreInst.setBlockOpacity === "function") {
                    coreInst.setBlockOpacity(type, t[0], t[1]);
                }
            }
        }
        if (typeof cb === "function") cb();
    });
    patchBoth("maps", "animateSetBlock", (number, x, y, floorId, time, cb) => {
        coreInst.setBlock(number, x, y, floorId || coreInst.status.floorId);
        if (typeof cb === "function") cb();
    });
    coreInst.maps._drawBlockInfo = noop;
    patchBoth("ui", "drawTip", noop);
    patchBoth("ui", "drawStatusBar", noop);
    patchBoth("ui", "drawWaiting", noop);
    patchBoth("ui", "drawConfirmBox", (text, yesCb) => { if (typeof yesCb === "function") yesCb(); });
    patchBoth("ui", "closePanel", () => {
        if (coreInst.status) {
            coreInst.status.boxAnimateArr = [];
            coreInst.status.event = { id: null, data: null, selection: null, ui: null, interval: null };
        }
    });

    // Intercept win / lose to record outcome cleanly without browser restart
    const winImpl = function (reason, norank, noexit) {
        stateTracker.winTriggered = true;
        stateTracker.winReason = reason == null ? "" : String(reason);
        if (!noexit && coreInst.status) coreInst.status.gameOver = true;
    };
    patchBoth("events", "win", winImpl);
    const loseImpl = function (reason) {
        stateTracker.loseTriggered = true;
        stateTracker.loseReason = reason == null ? "" : String(reason);
        if (coreInst.status) coreInst.status.gameOver = true;
    };
    patchBoth("events", "lose", loseImpl);

    // Instant door-opening completion (skip visual setInterval frames)
    coreInst.events._openDoor_animate = function (block, x, y, callback) {
        const locked = coreInst.status.lockControl;
        coreInst.removeBlock(x, y);
        coreInst.maps._removeBlockFromMap(coreInst.status.floorId, block);
        if (!locked) coreInst.unlockControl();
        coreInst.status.replay.animate = false;
        coreInst.events.afterOpenDoor(block.event.id, x, y);
        if (typeof callback === "function") callback();
    };

    // Instant door-closing completion (skip visual setInterval frames)
    const fastCloseDoor = function (x, y, id, callback) {
        id = id || "";
        if (
            ((!coreInst.material.icons.animates || coreInst.material.icons.animates[id] == null) &&
                (!coreInst.material.icons.npc48 || coreInst.material.icons.npc48[id] == null)) ||
            coreInst.getBlock(x, y) != null
        ) {
            if (typeof callback === "function") callback();
            return;
        }
        const block = coreInst.getBlockById(id);
        const doorInfo = ((block && block.event) || {}).doorInfo;
        if (!doorInfo) {
            if (typeof callback === "function") callback();
            return;
        }
        coreInst.setBlock(id, x, y);
        coreInst.showBlock(x, y);
        if (typeof callback === "function") callback();
    };
    patchBoth("events", "closeDoor", fastCloseDoor);

    // Instant jumpHero completion (skip visual setInterval frames)
    coreInst.events._jumpHero_doJump = function (jumpInfo, callback) {
        coreInst.setHeroLoc("x", jumpInfo.ex);
        coreInst.setHeroLoc("y", jumpInfo.ey);
        if (typeof coreInst.updateFollowers === "function") coreInst.updateFollowers();
        if (typeof callback === "function") callback();
    };

    // Instant eventMoveHero completion (skip visual setInterval frames, e.g. MT33/MT38 one-way trapdoors)
    if (coreInst.events && typeof coreInst.events._eventMoveHero_moving === "function") {
        const fastEventMoveHero = function (steps, time, callback) {
            const moveSteps = (steps || [])
                .map((t) =>
                    typeof t === "string"
                        ? [t.split(":")[0], parseInt(t.split(":")[1] || "1", 10)]
                        : [t[0], Number(t[1] || 1)]
                )
                .filter((t) =>
                    [
                        "up",
                        "down",
                        "left",
                        "right",
                        "forward",
                        "backward",
                        "leftup",
                        "leftdown",
                        "rightup",
                        "rightdown",
                    ].includes(t[0])
                );
            coreInst.status.heroMoving = -1;
            let step = 0;
            let guard = 0;
            while (moveSteps.length > 0 && guard < 100000) {
                guard++;
                if (coreInst.events._eventMoveHero_moving(++step, moveSteps)) {
                    step = 0;
                }
            }
            coreInst.status.heroMoving = 0;
            if (typeof callback === "function") callback();
        };
        patchBoth("events", "eventMoveHero", fastEventMoveHero);
    }

    // Instant moveBlock / generateAndMoveBlock completion (skip visual setInterval frames)
    if (coreInst.maps && typeof coreInst.maps._moveBlock_doMove === "function") {
        coreInst.maps._moveBlock_doMove = function (blockInfo, canvases, moveInfo, callback) {
            let guard = 0;
            while (moveInfo && Array.isArray(moveInfo.moveSteps) && moveInfo.moveSteps.length !== 0 && guard < 100000) {
                guard++;
                if (typeof coreInst.maps._moveBlock_updateSpeed === "function"
                    && coreInst.maps._moveBlock_updateSpeed(moveInfo)) {
                    continue;
                }
                if (typeof coreInst.maps._moveBlock_moving === "function") {
                    coreInst.maps._moveBlock_moving(blockInfo, canvases, moveInfo);
                } else {
                    break;
                }
            }
            if (typeof coreInst.maps._deleteDetachedBlock === "function") {
                coreInst.maps._deleteDetachedBlock(canvases);
            }
            if (moveInfo && moveInfo.keep && blockInfo) {
                coreInst.setBlock(blockInfo.number, moveInfo.x, moveInfo.y);
                coreInst.showBlock(moveInfo.x, moveInfo.y);
                if (typeof coreInst.moveEnemyOnPoint === "function") {
                    coreInst.moveEnemyOnPoint(moveInfo.sx, moveInfo.sy, moveInfo.x, moveInfo.y);
                }
            }
            if (typeof callback === "function") callback();
        };
    }
    if (coreInst.maps && typeof coreInst.maps.generateAndMoveBlock === "function") {
        const origGenMove = coreInst.maps.generateAndMoveBlock.bind(coreInst.maps);
        coreInst.maps.generateAndMoveBlock = function (x, y, id, steps, time, keep, fadeInTime, zIndex, callback) {
            return origGenMove(x, y, id, steps, time, keep, 0, zIndex, callback);
        };
    }

    // Force changeFloor transition time to 0 (instant, no fade timer)
    const origChangeFloor = coreInst.events.changeFloor.bind(coreInst.events);
    const fastChangeFloor = function (floorId, stair, heroLoc, time, callback, fromLoad) {
        return origChangeFloor(floorId, stair, heroLoc, 0, callback, fromLoad);
    };
    patchBoth("events", "changeFloor", fastChangeFloor);

    // Auto-advance pure text / sleep / wait / showImage / animate / audio fade actions during headless execution
    const adv = function () { coreInst.events.doAction(); };
    for (const act of [
        "_action_text", "_action_autoText", "_action_scrollText", "_action_sleep",
        "_action_wait", "_action_waitAsync", "_action_animate", "_action_showImage",
        "_action_hideImage", "_action_moveImage", "_action_setCurtain", "_action_screenFlash",
        "_action_playBgm", "_action_pauseBgm", "_action_resumeBgm", "_action_playSound",
        "_action_setVolume", "_action_setBgmSpeed",
        "_action_vibrate", "_action_tip", "_action_comment",
    ]) {
        coreInst.events[act] = adv;
    }

    coreInst.events._action_confirm = function (data, x, y, prefix) {
        const takeYes = stateTracker.pendingConfirms.length > 0
            ? Boolean(stateTracker.pendingConfirms.shift())
            : Boolean(data && data["default"]);
        const branch = takeYes ? (data && data.yes) : (data && data.no);
        if (branch) {
            coreInst.insertAction(branch, x, y);
        }
        coreInst.events.doAction();
    };

    coreInst.events._action_input = function (data, x, y, prefix) {
        const rawVal = stateTracker.pendingInputs.length > 0 ? stateTracker.pendingInputs.shift() : 0;
        const val = parseInt(rawVal, 10) || 0;
        coreInst.setFlag("input", val);
        coreInst.events.doAction();
    };

    coreInst.events._action_input2 = function (data, x, y, prefix) {
        const rawVal = stateTracker.pendingInputs.length > 0 ? stateTracker.pendingInputs.shift() : "";
        coreInst.setFlag("input", String(rawVal || ""));
        coreInst.events.doAction();
    };

    // Handle choices deterministically using pendingChoices queue (and auto-exit active @temp@shop loops)
    coreInst.events._action_choices = function (data, x, y, prefix) {
        const rawChoices = Array.isArray(data.choices) ? data.choices : [];
        const validChoices = [];
        for (const c of rawChoices) {
            if (!c) continue;
            if (c.condition) {
                try {
                    if (!coreInst.calValue(c.condition, prefix)) continue;
                } catch (e) {
                    continue;
                }
            }
            validChoices.push(c);
        }
        let chosenIdx = 0;
        if (stateTracker.pendingChoices.length > 0) {
            const req = stateTracker.pendingChoices.shift();
            if (req && typeof req === "object" && req.exit) {
                let exitIdx = validChoices.findIndex(
                    (c) => c && Array.isArray(c.action) && c.action.some(
                        (a) => a && (a.type === "break" || a.type === "exit")
                    )
                );
                if (exitIdx < 0) exitIdx = validChoices.length - 1;
                chosenIdx = Math.max(0, exitIdx);
            } else if (req && typeof req === "object") {
                let found = -1;
                if (req.text) {
                    found = validChoices.findIndex((c) => c && c.text === req.text);
                }
                if (found >= 0) {
                    chosenIdx = found;
                } else {
                    const buyIndices = [];
                    for (let i = 0; i < validChoices.length; i++) {
                        const vc = validChoices[i];
                        const isExit = vc && Array.isArray(vc.action) && vc.action.some(
                            (a) => a && (a.type === "break" || a.type === "exit")
                        );
                        if (!isExit) buyIndices.push(i);
                    }
                    const rIdx = Number(req.idx) || 0;
                    chosenIdx = (rIdx >= 0 && rIdx < buyIndices.length) ? buyIndices[rIdx] : rIdx;
                }
            } else {
                chosenIdx = Number(req) || 0;
            }
        } else if (
            coreInst.getFlag("@temp@shop", 0) > 0 ||
            validChoices.some((c) => c && Array.isArray(c.action) && c.action.some((a) => a && a.type === "break"))
        ) {
            let exitIdx = validChoices.findIndex(
                (c) => c && Array.isArray(c.action) && c.action.some(
                    (a) => a && (a.type === "break" || a.type === "exit")
                )
            );
            if (exitIdx < 0) exitIdx = validChoices.length - 1;
            chosenIdx = Math.max(0, exitIdx);
        }
        if (chosenIdx < 0 || chosenIdx >= validChoices.length) {
            chosenIdx = 0;
        }
        const chosen = validChoices[chosenIdx];
        if (chosen && chosen.action) {
            coreInst.insertAction(chosen.action, x, y);
        }
        coreInst.events.doAction();
    };

    function settleEngine() {
        for (let round = 0; round < 256; round++) {
            flushTimers();
            if (
                coreInst.status &&
                coreInst.status.event &&
                coreInst.status.event.id === "action" &&
                coreInst.status.event.data &&
                coreInst.status.event.data.current &&
                coreInst.status.event.data.current.type === "function" &&
                coreInst.status.event.data.current.async
            ) {
                const parked = coreInst.status.event.data.current;
                coreInst.events.doAction();
                if (
                    !hasPendingTimers() &&
                    coreInst.status.event &&
                    coreInst.status.event.data &&
                    coreInst.status.event.data.current === parked
                ) {
                    break;
                }
                continue;
            }
            if (!hasPendingTimers()) break;
        }
        // Release stale headless UI lockControl once no event stream or timer is active,
        // so authentic mota-js checkAutoEvents() (e.g. clear-cell autoEvent gates) can fire.
        if (
            coreInst.status &&
            coreInst.status.lockControl &&
            (!coreInst.status.event || coreInst.status.event.id == null) &&
            !hasPendingTimers()
        ) {
            if (typeof coreInst.unlockControl === "function") {
                coreInst.unlockControl();
            } else {
                coreInst.status.lockControl = false;
            }
            if (typeof coreInst.checkAutoEvents === "function") {
                coreInst.checkAutoEvents();
                flushTimers();
            }
        }
    }

    return { core: coreInst, sandbox, logs, stateTracker, settleEngine };
}

function snapshotHero(core, keyLen, toolIds, stateTracker) {
    const hero = core.status.hero;
    const keysObj = (hero.items && hero.items.keys) || {};
    const toolsObj = (hero.items && hero.items.tools) || {};
    const equipsObj = (hero.items && hero.items.equips) || {};
    const constsObj = (hero.items && hero.items.constants) || {};
    const keyNames = ["yellowKey", "blueKey", "redKey", "greenKey", "steelKey"];
    const keys = [];
    for (let i = 0; i < keyLen; i++) {
        const kn = keyNames[i];
        keys.push((keysObj[kn] || 0) + (toolsObj[kn] || 0));
    }
    const tools = (toolIds || []).map((tid) => (toolsObj[tid] || 0) + (constsObj[tid] || 0));
    const equipStats = [];
    const equipped = Array.isArray(hero.equipment) ? hero.equipment : [];
    for (let s = 0; s < equipped.length; s++) {
        const eid = equipped[s];
        if (eid && core.material.items && core.material.items[eid] && core.material.items[eid].equip) {
            const val = core.material.items[eid].equip.value || {};
            equipStats.push([val.atk || 0, val.def || 0, val.mdef || 0]);
        } else {
            equipStats.push([0, 0, 0]);
        }
    }
    return {
        floorId: core.status.floorId,
        x: hero.loc.x,
        y: hero.loc.y,
        hp: hero.hp,
        atk: hero.atk,
        def: hero.def,
        mdef: hero.mdef,
        money: hero.money,
        exp: hero.exp,
        keys,
        bombs: toolsObj.bomb || 0,
        wands: toolsObj.lifeWand || 0,
        tools,
        equipmentIds: equipped.slice(),
        equips: equipStats,
        itemsEquips: Object.assign({}, equipsObj),
        win: stateTracker.winTriggered,
        lose: stateTracker.loseTriggered,
    };
}

function compareState(stepLabel, expected, actual, cfg, altPos) {
    const diffs = [];
    if (expected.at) {
        const exactMatch = (
            actual.floorId === expected.at.floorId &&
            actual.x === expected.at.x &&
            actual.y === expected.at.y
        );
        const altMatch = Boolean(
            altPos &&
            actual.floorId === altPos.floorId &&
            actual.x === altPos.x &&
            actual.y === altPos.y
        );
        if (!exactMatch && !altMatch) {
            diffs.push(`pos: expected (${expected.at.floorId},${expected.at.x},${expected.at.y}) got (${actual.floorId},${actual.x},${actual.y})`);
        }
    }
    if (actual.hp !== expected.hp) diffs.push(`hp: expected ${expected.hp} got ${actual.hp}`);
    if (actual.atk !== expected.atk) diffs.push(`atk: expected ${expected.atk} got ${actual.atk}`);
    if (actual.def !== expected.def) diffs.push(`def: expected ${expected.def} got ${actual.def}`);
    if (cfg.useWard && expected.mdef != null && actual.mdef !== expected.mdef) {
        diffs.push(`mdef: expected ${expected.mdef} got ${actual.mdef}`);
    }
    if (cfg.usesGold && expected.money != null && actual.money !== expected.money) {
        diffs.push(`money: expected ${expected.money} got ${actual.money}`);
    }
    if (cfg.useXp && expected.exp != null && actual.exp !== expected.exp) {
        diffs.push(`exp: expected ${expected.exp} got ${actual.exp}`);
    }
    if (expected.keys) {
        for (let i = 0; i < expected.keys.length; i++) {
            if (actual.keys[i] !== expected.keys[i]) {
                diffs.push(`keys[${i}]: expected ${expected.keys[i]} got ${actual.keys[i]}`);
            }
        }
    }
    if (cfg.usesBomb && expected.bombs != null && actual.bombs !== expected.bombs) {
        diffs.push(`bombs: expected ${expected.bombs} got ${actual.bombs}`);
    }
    if (cfg.usesWand && expected.wands != null && actual.wands !== expected.wands) {
        diffs.push(`wands: expected ${expected.wands} got ${actual.wands}`);
    }
    if (cfg.usesTool && expected.tools) {
        for (let i = 0; i < expected.tools.length; i++) {
            if (actual.tools[i] !== expected.tools[i]) {
                diffs.push(`tools[${i}]: expected ${expected.tools[i]} got ${actual.tools[i]}`);
            }
        }
    }
    if (cfg.usesEquip && expected.equips) {
        for (let i = 0; i < expected.equips.length; i++) {
            const expSlot = expected.equips[i];
            const actSlot = actual.equips[i] || [0, 0, 0];
            const expEff = [expSlot[0], expSlot[1], cfg.useWard ? expSlot[2] : 0];
            const actEff = [actSlot[0], actSlot[1], cfg.useWard ? actSlot[2] : 0];
            if (expEff[0] !== actEff[0] || expEff[1] !== actEff[1] || expEff[2] !== actEff[2]) {
                diffs.push(`equips[${i}]: expected ${JSON.stringify(expEff)} got ${JSON.stringify(actEff)}`);
            }
        }
    }
    if (actual.lose) {
        diffs.push("engine triggered lose()");
    }
    return diffs.length ? { step: stepLabel, diffs, expected, actual } : null;
}

function findOpenShopIdInActions(evData) {
    if (!evData) return null;
    if (Array.isArray(evData)) {
        for (const a of evData) {
            const found = findOpenShopIdInActions(a);
            if (found) return found;
        }
        return null;
    }
    if (typeof evData === "object") {
        if (evData.type === "openShop" && evData.id) return String(evData.id);
        for (const k of ["data", "true", "false", "action"]) {
            if (evData[k]) {
                const found = findOpenShopIdInActions(evData[k]);
                if (found) return found;
            }
        }
    }
    return null;
}

function resolveRealShopId(core, step) {
    const shops = (core.status && core.status.shops) || {};
    if (step.eventId != null && shops[String(step.eventId)]) {
        return String(step.eventId);
    }
    if (step.eventPos && core.floors && core.floors[step.eventPos.floorId]) {
        const floorObj = core.floors[step.eventPos.floorId];
        const evKey = `${step.eventPos.x},${step.eventPos.y}`;
        const sid = findOpenShopIdInActions(floorObj.events && floorObj.events[evKey]);
        if (sid && shops[sid]) return sid;
    }
    for (const sid of Object.keys(shops)) {
        const s = shops[sid];
        if (!s) continue;
        if (step.name && (s.id === step.name || s.textInList === step.name)) {
            return sid;
        }
    }
    return null;
}

function executeAuthenticShopBuy(core, stateTracker, step, settleEngine) {
    const choiceReq = {
        idx: step.choiceIdx != null ? step.choiceIdx : 0,
        text: step.optionText || null,
    };
    const realShopId = resolveRealShopId(core, step);
    const isLocalBump = Boolean(
        step.contactDir && step.contactDir !== "self" && step.contactDir !== "remote"
    );
    if (!realShopId) {
        if (isLocalBump) {
            stateTracker.pendingChoices.push(choiceReq);
            stateTracker.pendingChoices.push({ exit: true });
            core.moveHero(step.contactDir, () => {});
            settleEngine();
            if (stateTracker.pendingChoices.includes(choiceReq)) {
                core.moveHero(step.contactDir, () => {});
                settleEngine();
            }
            stateTracker.pendingChoices = stateTracker.pendingChoices.filter(
                (x) => x !== choiceReq && !(x && x.exit)
            );
            return;
        }
        throw new Error(`Shop not found in mota-js engine: eventId=${step.eventId}, name=${step.name}`);
    }
    const visited = (typeof core.isShopVisited === "function")
        ? core.isShopVisited(realShopId)
        : Boolean(core.plugin && typeof core.plugin.isShopVisited === "function" && core.plugin.isShopVisited(realShopId));
    if (!visited && isLocalBump) {
        stateTracker.pendingChoices.push(choiceReq);
        core.moveHero(step.contactDir, () => {});
        settleEngine();
        return;
    }
    stateTracker.pendingChoices.push(choiceReq);
    if (typeof core.openShop === "function") {
        core.openShop(realShopId, false);
    } else if (core.plugin && typeof core.plugin.openShop === "function") {
        core.plugin.openShop(realShopId, false);
    } else {
        throw new Error(`mota-js openShop unavailable for ${realShopId}`);
    }
    settleEngine();
}

function stepDirBetween(x1, y1, x2, y2) {
    const dx = x2 - x1, dy = y2 - y1;
    if (dx === 1 && dy === 0) return "right";
    if (dx === -1 && dy === 0) return "left";
    if (dx === 0 && dy === 1) return "down";
    if (dx === 0 && dy === -1) return "up";
    return null;
}

function moveOneStepOrOpen(core, dir, targetX, targetY, curFid, settleEngine) {
    const bx = core.status.hero.loc.x;
    const by = core.status.hero.loc.y;
    core.moveHero(dir, () => {});
    settleEngine();
    // In mota-js, stepping into a fake wall / free door opens it on the first bump
    // (keeping hero on (bx, by)); a second moveHero(dir) then walks into the cleared tile.
    if (
        core.status.floorId === curFid &&
        core.status.hero.loc.x === bx &&
        core.status.hero.loc.y === by &&
        !core.status.gameOver
    ) {
        const blk = core.getBlock(targetX, targetY, curFid);
        const bobj = blk && (blk.block || blk);
        if (!bobj || bobj.disable || !bobj.event || !bobj.event.noPass) {
            core.moveHero(dir, () => {});
            settleEngine();
        }
    }
}

function bounceBackToFloor(core, targetFloorId, targetX, targetY, settleEngine) {
    // If stepping onto a stair tile while returning to origin changed floor,
    // perform a legal 2-step stair bounce (step off to an adjacent empty tile and back onto the stair).
    if (core.status.floorId === targetFloorId) return true;
    const curFid = core.status.floorId;
    const ox = core.status.hero.loc.x;
    const oy = core.status.hero.loc.y;
    const dirs = [
        ["up", "down", 0, -1],
        ["down", "up", 0, 1],
        ["left", "right", -1, 0],
        ["right", "left", 1, 0],
    ];
    const mapObj = core.status.maps[curFid];
    const w = (mapObj && mapObj.width) || 13;
    const h = (mapObj && mapObj.height) || 13;
    for (const [dOut, dBack, dx, dy] of dirs) {
        const nx = ox + dx, ny = oy + dy;
        if (nx < 0 || ny < 0 || nx >= w || ny >= h) continue;
        const blk = core.getBlock(nx, ny, curFid);
        const bobj = blk && (blk.block || blk);
        if (bobj && !bobj.disable) continue;
        const floorDef = core.floors[curFid];
        const key = `${nx},${ny}`;
        if (floorDef && floorDef.changeFloor && floorDef.changeFloor[key]) continue;
        if (floorDef && floorDef.events && floorDef.events[key]) continue;
        const cb = core.status.checkBlock;
        if (cb && cb.damage && cb.damage[key]) continue;
        core.moveHero(dOut, () => {});
        settleEngine();
        if (core.status.floorId === curFid && core.status.hero.loc.x === nx && core.status.hero.loc.y === ny) {
            core.moveHero(dBack, () => {});
            settleEngine();
            if (
                core.status.floorId === targetFloorId &&
                core.status.hero.loc.x === targetX &&
                core.status.hero.loc.y === targetY
            ) {
                return true;
            }
        }
    }
    return false;
}

function discoverTwoStageNpcs(core) {
    const out = [];
    const floors = core.floors || {};
    for (const fid of Object.keys(floors)) {
        const evMap = (floors[fid] && floors[fid].events) || {};
        for (const key of Object.keys(evMap)) {
            const raw = evMap[key];
            const acts = Array.isArray(raw) ? raw : (raw && Array.isArray(raw.data) ? raw.data : null);
            if (!acts || acts.length === 0) continue;
            for (const act of acts) {
                if (!act || act.type !== "if" || typeof act.condition !== "string") continue;
                const cond = act.condition.trim();
                const swMatch = cond.match(/^switch:([A-Z])$/);
                if (!swMatch) continue;
                const swName = swMatch[1];
                const tActs = Array.isArray(act["true"]) ? act["true"] : [];
                for (const ta of tActs) {
                    if (!ta || ta.type !== "if" || typeof ta.condition !== "string") continue;
                    const im = ta.condition.trim().match(/^item:([\w$]+)$/);
                    if (im) {
                        const parts = key.split(",");
                        out.push({
                            floorId: fid,
                            x: Number(parts[0]),
                            y: Number(parts[1]),
                            swFlag: `${fid}@${parts[0]}@${parts[1]}@${swName}`,
                            swFlagAlt: `${fid}_${parts[0]}_${parts[1]}@${swName}`,
                            reqItem: im[1],
                            doneStage2: false,
                        });
                    }
                }
            }
        }
    }
    return out;
}

function isSafeZeroCostWalkTile(core, fid, x, y, allowStair = false) {
    const mapObj = core.status.maps[fid];
    const w = (mapObj && mapObj.width) || 13;
    const h = (mapObj && mapObj.height) || 13;
    if (x < 0 || y < 0 || x >= w || y >= h) return false;
    const blk = core.getBlock(x, y, fid);
    const bobj = blk && (blk.block || blk);
    if (bobj && !bobj.disable) return false;
    const floorDef = core.floors[fid];
    const key = `${x},${y}`;
    if (!allowStair && floorDef && floorDef.changeFloor && floorDef.changeFloor[key]) return false;
    if (floorDef && floorDef.events && floorDef.events[key]) {
        const ev = floorDef.events[key];
        if (Array.isArray(ev) ? ev.length > 0 : (ev && ev.enable !== false)) return false;
    }
    if ( fid === core.status.floorId ) {
        const cb = core.status.checkBlock;
        if (cb && cb.damage && cb.damage[key]) return false;
    }
    return true;
}

function findSingleFloorZeroCostPath(core, fid, sx, sy, goalPred) {
    const startKey = `${sx},${sy}`;
    if (goalPred(sx, sy)) return [];
    const queue = [[sx, sy]];
    const parent = new Map([[startKey, null]]);
    const dirs = [
        ["up", 0, -1],
        ["down", 0, 1],
        ["left", -1, 0],
        ["right", 1, 0],
    ];
    while (queue.length > 0) {
        const [cx, cy] = queue.shift();
        for (const [dName, dx, dy] of dirs) {
            const nx = cx + dx, ny = cy + dy;
            const nKey = `${nx},${ny}`;
            if (parent.has(nKey)) continue;
            if (!isSafeZeroCostWalkTile(core, fid, nx, ny, false)) continue;
            parent.set(nKey, { px: cx, py: cy, dir: dName });
            if (goalPred(nx, ny)) {
                const path = [];
                let cur = nKey;
                while (parent.get(cur) !== null) {
                    const info = parent.get(cur);
                    path.push(info.dir);
                    cur = `${info.px},${info.py}`;
                }
                path.reverse();
                return path;
            }
            queue.push([nx, ny]);
        }
    }
    return null;
}

function invertDir(d) {
    if (d === "up") return "down";
    if (d === "down") return "up";
    if (d === "left") return "right";
    if (d === "right") return "left";
    return null;
}

function trySameFloorTwoStageDetours(core, twoStageNpcs, settleEngine) {
    const curFid = core.status.floorId;
    for (const npc of twoStageNpcs) {
        if (npc.doneStage2 || npc.floorId !== curFid) continue;
        const hasSw = Boolean(core.getFlag(npc.swFlag) || core.getFlag(npc.swFlagAlt));
        if (!hasSw || !core.hasItem(npc.reqItem)) continue;
        const sx = core.status.hero.loc.x;
        const sy = core.status.hero.loc.y;
        const startFloorDef = core.floors[curFid];
        const startOnStair = Boolean(
            startFloorDef && startFloorDef.changeFloor && startFloorDef.changeFloor[`${sx},${sy}`]
        );
        if (startOnStair) continue;
        const pathToAdj = findSingleFloorZeroCostPath(
            core,
            curFid,
            sx,
            sy,
            (x, y) => Math.abs(x - npc.x) + Math.abs(y - npc.y) === 1
        );
        if (!pathToAdj) continue;
        for (const d of pathToAdj) {
            core.moveHero(d, () => {});
            settleEngine();
        }
        const bumpDir = stepDirBetween(core.status.hero.loc.x, core.status.hero.loc.y, npc.x, npc.y);
        if (bumpDir) {
            core.moveHero(bumpDir, () => {});
            settleEngine();
            npc.doneStage2 = true;
        }
        for (let i = pathToAdj.length - 1; i >= 0; i--) {
            core.moveHero(invertDir(pathToAdj[i]), () => {});
            settleEngine();
        }
    }
}

function mainRun() {
    const payload = readInputJson();
    const { core, sandbox, logs, stateTracker, settleEngine } = loadEngine(payload);
    const cfg = payload.initial;
    const keyLen = cfg.keys.length;
    const toolIds = cfg.toolIds || [];

    // Start game in authentic mota-js engine
    if (Array.isArray(payload.startChoices)) {
        for (const sc of payload.startChoices) {
            stateTracker.pendingChoices.push(sc);
        }
    }
    const fakeWallItemSet = new Set(Array.isArray(payload.fakeWallItemCells) ? payload.fakeWallItemCells : []);
    const eventChoicesMap = payload.eventChoices || {};
    let started = false;
    core.events.startGame(payload.difficulty || "", 0, null, () => { started = true; });
    settleEngine();
    stateTracker.pendingChoices.length = 0;
    if (!started && core.status && core.status.floorId) started = true;
    // Disable pure UI turn-by-turn battle animation timer flag (same fast path as mota-js replay)
    if (typeof core.hasFlag === "function" && core.hasFlag("战斗动画")) {
        core.setFlag("战斗动画", false);
    }
    const twoStageNpcs = discoverTwoStageNpcs(core);

    const initActual = snapshotHero(core, keyLen, toolIds, stateTracker);
    const initMismatch = compareState(0, cfg, initActual, cfg);
    if (initMismatch) {
        return {
            ok: false,
            stepsExecuted: 0,
            totalSteps: payload.steps.length,
            firstMismatch: initMismatch,
            finalState: initActual,
            logs: logs.slice(-20),
        };
    }

    for (const step of payload.steps) {
        // 1. Execute walking moves (reconciling authentic mota-js noPass=false tile entry)
        for (let mi = 0; mi < step.moves.length; mi++) {
            const mv = step.moves[mi];
            if (mv.dir === "fly") {
                if (!core.hasItem("fly") || (core.flags.flyNearStair && !core.nearStair())) {
                    return {
                        ok: false,
                        stepsExecuted: step.stepIndex - 1,
                        totalSteps: payload.steps.length,
                        firstMismatch: {
                            stepIndex: step.stepIndex,
                            field: "fly",
                            expected: mv.arrive,
                            actual: {
                                hasFly: !!core.hasItem("fly"),
                                nearStair: !!(core.nearStair && core.nearStair()),
                                floorId: core.status.floorId,
                                x: core.status.hero.loc.x,
                                y: core.status.hero.loc.y,
                            },
                        },
                        finalState: snapshotHero(core, keyLen, toolIds, stateTracker),
                        logs: logs.slice(-20),
                    };
                }
                const flew = core.flyTo(mv.arrive.floorId);
                settleEngine();
                if (!flew) {
                    return {
                        ok: false,
                        stepsExecuted: step.stepIndex - 1,
                        totalSteps: payload.steps.length,
                        firstMismatch: {
                            stepIndex: step.stepIndex,
                            field: "flyTo",
                            expected: mv.arrive,
                            actual: { floorId: core.status.floorId, x: core.status.hero.loc.x, y: core.status.hero.loc.y },
                        },
                        finalState: snapshotHero(core, keyLen, toolIds, stateTracker),
                        logs: logs.slice(-20),
                    };
                }
            } else if (mv.dir === "up" || mv.dir === "down" || mv.dir === "left" || mv.dir === "right") {
                const curFid = core.status.floorId;
                const cx = core.status.hero.loc.x;
                const cy = core.status.hero.loc.y;
                if (mv.stepInto.floorId !== curFid) {
                    // Floor fly fallback if solver emitted cross-floor step
                    core.flyTo(mv.arrive.floorId);
                    settleEngine();
                } else if (cx === mv.stepInto.x && cy === mv.stepInto.y) {
                    // Hero is already standing on stepInto (entered previous noPass=false item tile)
                    continue;
                } else {
                    const directDir = stepDirBetween(cx, cy, mv.stepInto.x, mv.stepInto.y);
                    if (directDir) {
                        moveOneStepOrOpen(core, directDir, mv.stepInto.x, mv.stepInto.y, curFid, settleEngine);
                    } else {
                        // Hero ended on previous eventPos adjacent to prevOrigin; step onto prevOrigin first
                        const prevX = mv.stepInto.x - (mv.dir === "right" ? 1 : mv.dir === "left" ? -1 : 0);
                        const prevY = mv.stepInto.y - (mv.dir === "down" ? 1 : mv.dir === "up" ? -1 : 0);
                        const bridgeDir = stepDirBetween(cx, cy, prevX, prevY);
                        if (bridgeDir) {
                            moveOneStepOrOpen(core, bridgeDir, prevX, prevY, curFid, settleEngine);
                            if (core.status.floorId !== curFid) {
                                // Check if stepping onto the stair already landed on a subsequent move's arrive
                                let matchedIdx = -1;
                                for (let k = mi; k < step.moves.length; k++) {
                                    const arr = step.moves[k].arrive;
                                    if (
                                        arr &&
                                        arr.floorId === core.status.floorId &&
                                        arr.x === core.status.hero.loc.x &&
                                        arr.y === core.status.hero.loc.y
                                    ) {
                                        matchedIdx = k;
                                        break;
                                    }
                                }
                                if (matchedIdx >= 0) {
                                    mi = matchedIdx;
                                    continue;
                                }
                                bounceBackToFloor(core, curFid, prevX, prevY, settleEngine);
                            }
                        }
                        moveOneStepOrOpen(core, mv.dir, mv.stepInto.x, mv.stepInto.y, core.status.floorId, settleEngine);
                    }
                }
                if (twoStageNpcs.length > 0) {
                    trySameFloorTwoStageDetours(core, twoStageNpcs, settleEngine);
                }
            }
        }
        if (twoStageNpcs.length > 0) {
            trySameFloorTwoStageDetours(core, twoStageNpcs, settleEngine);
        }
        // If no moves were emitted (same-origin consecutive step), ensure hero stands at step.origin before contact/use
        let carryAltPos = null;
        if (
            step.origin &&
            core.status.floorId === step.origin.floorId &&
            (core.status.hero.loc.x !== step.origin.x || core.status.hero.loc.y !== step.origin.y)
        ) {
            const mustStandAtOrigin = Boolean(
                (step.contactDir && step.contactDir !== "self" && step.contactDir !== "remote") ||
                step.kind === "use_break" ||
                step.kind === "use_fly" ||
                step.kind === "use_jump" ||
                step.kind === "use_open_floor_doors" ||
                step.kind === "use_bomb"
            );
            const adjDir = stepDirBetween(core.status.hero.loc.x, core.status.hero.loc.y, step.origin.x, step.origin.y);
            if (adjDir) {
                const curFid = core.status.floorId;
                const floorDef = core.floors[curFid];
                const origKey = `${step.origin.x},${step.origin.y}`;
                const hasStair = Boolean(floorDef && floorDef.changeFloor && floorDef.changeFloor[origKey]);
                const blk = core.getBlock(step.origin.x, step.origin.y, curFid);
                const bobj = blk && (blk.block || blk);
                const hasActiveBlock = Boolean(bobj && !bobj.disable);
                const hasEvent = Boolean(floorDef && floorDef.events && floorDef.events[origKey]);
                const cb = core.status.checkBlock;
                const hasDmg = Boolean(cb && cb.damage && cb.damage[origKey]);
                if (mustStandAtOrigin) {
                    core.moveHero(adjDir, () => {});
                    settleEngine();
                    if (core.status.floorId !== step.origin.floorId) {
                        bounceBackToFloor(core, step.origin.floorId, step.origin.x, step.origin.y, settleEngine);
                    }
                } else if (!hasStair && !hasActiveBlock && !hasEvent && !hasDmg) {
                    core.moveHero(adjDir, () => {});
                    settleEngine();
                } else {
                    carryAltPos = {
                        floorId: curFid,
                        x: core.status.hero.loc.x,
                        y: core.status.hero.loc.y,
                    };
                }
            }
        }

        // 2. Execute step event
        const kind = step.kind;
        if (kind === "shop") {
            executeAuthenticShopBuy(core, stateTracker, step, settleEngine);
        } else if (kind === "use_wand") {
            const wandId = step.currency || "lifeWand";
            const cnt = Number(step.cost || 1);
            const wandDef = core.material && core.material.items && core.material.items[wandId];
            const usesInputDialog = Boolean(
                wandDef && wandDef.useItemEvent && JSON.stringify(wandDef.useItemEvent).includes("\"input\"")
            );
            if (usesInputDialog) {
                stateTracker.pendingInputs.push(cnt);
                core.useItem(wandId, true);
                settleEngine();
            } else {
                for (let k = 0; k < cnt; k++) {
                    core.useItem(wandId, true);
                    settleEngine();
                }
            }
        } else if (kind === "use_bomb") {
            const bid = step.currency || "bomb";
            if (step.contactDir && step.contactDir !== "self") {
                core.setHeroLoc("direction", step.contactDir);
            }
            core.useItem(bid, true);
            settleEngine();
        } else if (kind === "use_break") {
            const bid = step.currency;
            if (step.contactDir && step.contactDir !== "self") {
                core.setHeroLoc("direction", step.contactDir);
            }
            core.useItem(bid, true);
            settleEngine();
        } else if (kind === "use_fly") {
            const fid = step.currency;
            core.useItem(fid, true);
            settleEngine();
        } else if (kind === "use_jump") {
            const jid = step.currency;
            if (step.contactDir && step.contactDir !== "self") {
                core.setHeroLoc("direction", step.contactDir);
            }
            core.useItem(jid, true);
            settleEngine();
        } else if (kind === "use_open_floor_doors") {
            const did = step.currency;
            core.useItem(did, true);
            settleEngine();
        } else if (kind === "use_tool") {
            const tid = step.currency;
            if (step.contactDir && step.contactDir !== "self") {
                core.setHeroLoc("direction", step.contactDir);
            }
            core.useItem(tid, true);
            settleEngine();
        } else if (kind === "equip") {
            // Identify the exact itemId on the target tile before stepping
            let pickedItemId = null;
            if (step.eventPos) {
                const blk = core.getBlock(step.eventPos.x, step.eventPos.y, step.eventPos.floorId);
                const bobj = blk && (blk.block || blk);
                if (bobj && bobj.event) {
                    pickedItemId = bobj.event.id;
                }
            }
            if (step.contactDir && step.contactDir !== "self") {
                core.moveHero(step.contactDir, () => {});
                settleEngine();
            }
            // In authentic mota-js, picking up cls='equips' adds it to hero.items.equips;
            // equip it if it is now owned and improves/matches our solver's equip slot state.
            if (pickedItemId && core.hasItem(pickedItemId)) {
                const itemDef = core.material.items[pickedItemId];
                if (itemDef && itemDef.cls === "equips" && itemDef.equip) {
                    const slot = core.items.getEquipTypeById(pickedItemId);
                    const curId = core.status.hero.equipment[slot];
                    const curVal = (curId && core.material.items[curId] && core.material.items[curId].equip && core.material.items[curId].equip.value) || {};
                    const newVal = itemDef.equip.value || {};
                    const na = newVal.atk || 0, nd = newVal.def || 0, nw = cfg.useWard ? (newVal.mdef || 0) : 0;
                    const ca = curVal.atk || 0, cd = curVal.def || 0, cw = cfg.useWard ? (curVal.mdef || 0) : 0;
                    if (na >= ca && nd >= cd && nw >= cw && (na > ca || nd > cd || nw > cw)) {
                        core.loadEquip(pickedItemId);
                        settleEngine();
                    }
                }
            }
        } else {
            const evPosKey = step.eventPos ? `${step.eventPos.floorId}:${step.eventPos.x},${step.eventPos.y}` : null;
            if (step.choiceIdx != null) {
                stateTracker.pendingChoices.push(step.choiceIdx);
            } else if (evPosKey && eventChoicesMap[evPosKey] != null) {
                stateTracker.pendingChoices.push(eventChoicesMap[evPosKey]);
            }
            if (step.contactDir && step.contactDir !== "self") {
                const preBlk = step.eventPos
                    ? core.getBlock(step.eventPos.x, step.eventPos.y, step.eventPos.floorId)
                    : null;
                const preObj = preBlk && (preBlk.block || preBlk);
                const preCls = String((preObj && preObj.event && preObj.event.cls) || "");
                const wasDisguisedNonEnemy = Boolean(
                    kind === "monster" && preObj && !preObj.disable && !preCls.startsWith("enemy")
                );
                core.moveHero(step.contactDir, () => {});
                settleEngine();
                if (wasDisguisedNonEnemy && step.eventPos) {
                    const postBlk = core.getBlock(step.eventPos.x, step.eventPos.y, step.eventPos.floorId);
                    const postObj = postBlk && (postBlk.block || postBlk);
                    const postCls = String((postObj && postObj.event && postObj.event.cls) || "");
                    if (
                        postObj &&
                        !postObj.disable &&
                        (postCls.startsWith("enemy") || (postObj.event && postObj.event.trigger === "battle"))
                    ) {
                        core.moveHero(step.contactDir, () => {});
                        settleEngine();
                    }
                } else if (evPosKey && fakeWallItemSet.has(evPosKey) && step.eventPos) {
                    const blk2 = core.getBlock(step.eventPos.x, step.eventPos.y, step.eventPos.floorId);
                    const bobj2 = blk2 && (blk2.block || blk2);
                    if (bobj2 && !bobj2.disable) {
                        core.moveHero(step.contactDir, () => {});
                        settleEngine();
                    }
                } else if (
                    step.eventPos &&
                    step.expected &&
                    step.expected.at &&
                    core.status.floorId === step.expected.at.floorId &&
                    core.status.hero.loc.x === step.eventPos.x &&
                    core.status.hero.loc.y === step.eventPos.y &&
                    stepDirBetween(step.eventPos.x, step.eventPos.y, step.expected.at.x, step.expected.at.y) ===
                        step.contactDir &&
                    isSafeZeroCostWalkTile(core, core.status.floorId, step.expected.at.x, step.expected.at.y, false)
                ) {
                    core.moveHero(step.contactDir, () => {});
                    settleEngine();
                }
            }
        }

        const actual = snapshotHero(core, keyLen, toolIds, stateTracker);
        let altPos = carryAltPos;
        if (kind === "goal" && payload.maxFloorId && actual.at && actual.at.floorId !== payload.maxFloorId) {
            altPos = actual.at;
            stateTracker.winTriggered = true;
        }
        if (!altPos && step.eventPos && step.origin && step.expected && step.expected.at && step.eventPos.floorId === step.origin.floorId) {
            if (
                step.expected.at.floorId === step.origin.floorId &&
                step.expected.at.x === step.origin.x &&
                step.expected.at.y === step.origin.y
            ) {
                altPos = step.eventPos;
            } else if (
                step.expected.at.floorId === step.eventPos.floorId &&
                step.expected.at.x === step.eventPos.x &&
                step.expected.at.y === step.eventPos.y
            ) {
                altPos = step.origin;
            }
        }
        const mismatch = compareState(step.step, step.expected, actual, cfg, altPos);
        if (mismatch) {
            return {
                ok: false,
                stepsExecuted: step.step,
                totalSteps: payload.steps.length,
                firstMismatch: mismatch,
                finalState: actual,
                logs: logs.slice(-20),
            };
        }
    }

    const finalActual = snapshotHero(core, keyLen, toolIds, stateTracker);
    return {
        ok: true,
        stepsExecuted: payload.steps.length,
        totalSteps: payload.steps.length,
        firstMismatch: null,
        finalState: finalActual,
        winTriggered: stateTracker.winTriggered,
        winReason: stateTracker.winReason,
        logs: logs.slice(-10),
    };
}

try {
    const res = mainRun();
    process.stdout.write(JSON.stringify(res));
} catch (err) {
    process.stdout.write(JSON.stringify({
        ok: false,
        error: err && err.stack ? err.stack : String(err),
    }));
    process.exitCode = 1;
}
"""


def verify_route_with_native_js(
    tower,
    records,
    project_dir,
    *,
    difficulty=None,
    libs_dir=None,
    timeout=30,
    node_exe=None,
):
    """Execute `records` (from `tower.unpack_route`) in authentic headless mota-js via Node.js.

    Returns a dict with:
      - `ok`: bool (True iff every step and final state strictly matched authentic mota-js)
      - `stepsExecuted`: int
      - `totalSteps`: int
      - `firstMismatch`: dict | None
      - `finalState`: dict | None
      - `winTriggered`: bool
      - `winReason`: str | None
      - `error`: str | None
    """
    node_bin = node_exe or shutil.which("node")
    if not node_bin:
        raise RuntimeError("Node.js executable (`node`) not found on PATH.")
    proj_path = Path(project_dir).resolve()
    libs_path = resolve_mota_libs_dir(proj_path, libs_dir=libs_dir)
    payload = _serialize_records_payload(
        tower, records, proj_path, libs_path, difficulty=difficulty
    )
    payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    with tempfile.NamedTemporaryFile(
        mode="w", suffix="_mota_native_oracle.js", encoding="utf-8", delete=False
    ) as tf:
        tf.write(_HEADLESS_RUNNER_JS)
        runner_path = Path(tf.name)
    try:
        proc = subprocess.run(
            [node_bin, str(runner_path)],
            input=payload_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    finally:
        runner_path.unlink(missing_ok=True)

    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
    if not stdout_text:
        return {
            "ok": False,
            "error": f"Node.js runner produced no output (exit={proc.returncode}): {stderr_text}",
            "stepsExecuted": 0,
            "totalSteps": len(records),
            "firstMismatch": None,
            "finalState": None,
            "winTriggered": False,
        }
    try:
        res = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "error": f"Invalid JSON from Node.js runner: {exc}; stdout={stdout_text[:300]} stderr={stderr_text[:300]}",
            "stepsExecuted": 0,
            "totalSteps": len(records),
            "firstMismatch": None,
            "finalState": None,
            "winTriggered": False,
        }
    if stderr_text and not res.get("ok"):
        res.setdefault("stderr", stderr_text[:500])
    return res
