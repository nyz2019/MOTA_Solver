"""Local HTTP/JSON companion sidecar and CLI for Chronicle of Scarlet (绯红编年史)."""
import argparse
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path

from .mechanics import (
    BuildModifiers,
    EquipmentItem,
    ScarletEnemy,
    ScarletEvent,
    ScarletRegion,
    ScarletSkill,
    ScarletState,
    TalentNode,
    UndoStack,
)
from .planner import advise_scarlet_live


OVERLAY_HTML = Path(__file__).with_name("overlay.html")


def build_demo_scarlet_region() -> ScarletRegion:
    """Build a self-contained Scarlet campaign region showcasing Q/W/E skills, R blood pool & F blood points."""
    cells = {(1, x, y) for x in range(5) for y in range(3)}
    # Remove decorative inner walls to create a clean 2-wing chamber leading to the Boss
    cells -= {(1, 1, 1), (1, 3, 1)}

    equipments = (
        EquipmentItem("laevateinn", "weapon", "莱瓦汀·初鸣", atk_flat=4, armor_pierce_pct=0.15),
        EquipmentItem("scarlet_cloak", "armor", "真红披风", def_flat=3, shield_per_battle=15),
    )
    talents = (
        TalentNode("crimson_feast", "血宴", lifesteal_on_kill=20, blood_pool_bonus_pct=0.20),
        TalentNode("destruction_1", "毁灭之心 I", atk_pct=0.10, damage_reduction_pct=0.05),
    )
    mods = BuildModifiers.aggregate(equipments, talents)

    skills = (
        ScarletSkill("Q", "禁忌·四重存在", "atk_buff", value=10, cooldown=2),
        ScarletSkill("W", "绯红结界", "shield", value=120, cooldown=2),
        ScarletSkill("E", "毁灭波动", "nuke", value=80, cooldown=3, blood_point_cost=1),
    )

    events = [
        ScarletEvent(1, (1, 0, 1), "monster", ScarletEnemy("红雾妖精", hp=70, attack=24, defense=10, gold=15, xp=10), "红雾妖精"),
        ScarletEvent(2, (1, 0, 0), "stat", ("atk", 3), "真红魔石(+3攻)"),
        ScarletEvent(3, (1, 4, 1), "monster", ScarletEnemy("暗夜侍卫", hp=110, attack=30, defense=14, gold=25, xp=15), "暗夜侍卫"),
        ScarletEvent(4, (1, 4, 0), "blood_pool", 180, "血之结晶(+180血池)"),
        ScarletEvent(5, (1, 2, 1), "monster", ScarletEnemy("绯红守门骑士", hp=220, attack=38, defense=18, gold=80, xp=50, boss=True), "绯红守门骑士(BOSS)"),
        ScarletEvent(6, (1, 2, 0), "goal", None, "战役通关点"),
    ]

    initial = ScarletState(
        at=(1, 2, 2),
        hp=220,
        max_hp=320,
        base_attack=14,
        base_defense=8,
        keys=(1, 0, 0),
        blood_pool=160,
        blood_points=2,
        cooldowns=(0, 0, 0),
    )
    return ScarletRegion(
        name="scarlet_demo_campaign_01",
        cells=cells,
        events=events,
        initial=initial,
        goal_at=(1, 2, 0),
        skills=skills,
        mods=mods,
    )


def make_scarlet_server(region: ScarletRegion, *, host="127.0.0.1", port=8766, seconds=1.5, width=160):
    """Create a local HTTP/JSON companion server with undo stack and interactive overlay UI."""
    undo_stack = UndoStack(region.initial)

    class ScarletHandler(BaseHTTPRequestHandler):
        def _send_bytes(self, code, content_type, body: bytes):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code, payload):
            self._send_bytes(code, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))

        def do_OPTIONS(self):
            self._send_json(204, {})

        def do_GET(self):
            if self.path in ("/", "/overlay.html"):
                if OVERLAY_HTML.is_file():
                    self._send_bytes(200, "text/html; charset=utf-8", OVERLAY_HTML.read_bytes())
                else:
                    self._send_json(404, {"error": "overlay_missing"})
                return
            if self.path == "/health":
                self._send_json(200, {"ok": True, "region": region.name, "undo_depth": undo_stack.depth})
                return
            if self.path == "/api/scarlet/advise":
                self._send_json(200, advise_scarlet_live(region, undo_stack.current, seconds=seconds, width=width))
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            if self.path == "/api/scarlet/undo":
                prev = undo_stack.undo()
                advice = advise_scarlet_live(region, undo_stack.current, seconds=seconds, width=width)
                advice["undone"] = prev is not None
                advice["undo_depth"] = undo_stack.depth
                self._send_json(200, advice)
                return

            if self.path == "/api/scarlet/advise":
                overrides = {}
                if "at" in body:
                    overrides["at"] = tuple(int(v) for v in body["at"])
                for field in ("hp", "max_hp", "base_attack", "base_defense", "gold", "xp", "blood_pool", "blood_points", "done"):
                    if field in body:
                        overrides[field] = int(body[field])
                if "cooldowns" in body:
                    overrides["cooldowns"] = tuple(int(c) for c in body["cooldowns"])
                if "keys" in body:
                    overrides["keys"] = tuple(int(k) for k in body["keys"])
                live = replace(undo_stack.current, **overrides) if overrides else undo_stack.current
                if overrides and body.get("record_undo", True):
                    undo_stack.push(live, body.get("label", "sync"))
                budget = float(body.get("seconds", seconds))
                advice = advise_scarlet_live(region, live, seconds=budget, width=width)
                advice["undo_depth"] = undo_stack.depth
                self._send_json(200, advice)
                return

            self._send_json(404, {"error": "not_found"})

        def log_message(self, format, *args):
            return

    return ThreadingHTTPServer((host, port), ScarletHandler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", help="Start Scarlet companion HTTP server & overlay UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--seconds", type=float, default=1.5)
    parser.add_argument("--width", type=int, default=160)
    args = parser.parse_args(argv)

    region = build_demo_scarlet_region()
    if args.serve:
        server = make_scarlet_server(region, host=args.host, port=args.port, seconds=args.seconds, width=args.width)
        print(f"Scarlet Companion listening on http://{args.host}:{args.port} (region={region.name})")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.shutdown()
        return

    advice = advise_scarlet_live(region, seconds=args.seconds, width=args.width)
    print(json.dumps(advice, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
