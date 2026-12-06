"""State transitions for a single rehearsal and its takes."""

from dataclasses import asdict
import json
import time
from uuid import uuid4

from ..redraft import redraft_view, sync_redraft
from ..scriptbook.script import Script


class Conflict(ValueError):
    pass


class Rehearsal:
    def __init__(self, script, adapter, clock=None):
        self.script = script
        self.adapter = adapter
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        self._script_cache = {}

    def script_for(self, room):
        """The script document a room actually rehearses.

        Rooms created after the redraft feature embed their own snapshot;
        legacy rooms fall back to the server's current script (the frozen
        baseline document).
        """
        public = room.get("script")
        if public is None:
            return self.script
        key = json.dumps(public, ensure_ascii=False, sort_keys=True)
        script = self._script_cache.get(key)
        if script is None:
            script = Script.from_public(public)
            self._script_cache[key] = script
        return script

    def start(self, scene_id, role):
        scene = self.script.scene(scene_id)
        if not any(line.role == role for line in scene.lines):
            raise ValueError("该场没有这个角色。")
        return {
            "id": uuid4().hex,
            "scene": scene_id,
            "role": role,
            "revision": 0,
            "hints": {},
            "script": self.script.public,
            "takes": [self.new_take(1)],
        }

    def new_take(self, number):
        return {"number": number, "status": "active", "started": self.clock(),
                "paused_at": None, "paused_total": 0, "events": []}

    def available(self, room):
        take = room["takes"][-1]
        if take["status"] != "active":
            return ()
        scene = self.script_for(room).scene(room["scene"])
        available = scene.available({event["line_id"] for event in take["events"]})
        redraft = redraft_view(room)
        if redraft and redraft["status"] == "waiting":
            # The marked new prerequisite is always the current required beat,
            # even if the draft's dependency graph does not wire it inline.
            existing = {line.id for line in available}
            extra = tuple(scene.line(gate["line_id"])
                          for gate in redraft["gates"]
                          if not gate["done"] and gate["line_id"] not in existing)
            available = tuple(available) + extra
        return available

    def view(self, room):
        current = room["takes"][-1]
        return {
            "id": room["id"], "revision": room["revision"], "scene": room["scene"],
            "role": room["role"], "status": current["status"], "take": current["number"],
            "script": room.get("script"),
            "redraft": redraft_view(room),
            "available": [
                {"id": line.id, "role": line.role, "text": line.text,
                 "hint": room["hints"].get(line.id, line.hint)}
                for line in self.available(room)
            ],
            "completed": [event["line_id"] for event in current["events"]],
            "hint_overrides": room["hints"],
        }

    def suggest(self, room, reading):
        if not isinstance(reading, str) or not reading.strip() or len(reading) > 500:
            raise ValueError("请输入 1 到 500 个字符的选读片段。")
        redraft = redraft_view(room)
        held = set(redraft.get("resume_line_ids", ())) if redraft and redraft["status"] == "waiting" else set()
        lines = [line for line in self.available(room)
                 if line.role == room["role"] and line.id not in held]
        eligible = {line.id for line in lines}
        return [asdict(candidate) for candidate in self.adapter.suggest(reading, lines)
                if candidate.line_id in eligible]

    def append(self, room, line, reading=None, matched=None):
        take = room["takes"][-1]
        events = take["events"]
        elapsed = max(0, self.clock() - take["started"] - take["paused_total"],
                      events[-1]["at_ms"] if events else 0)
        event = {
            "id": uuid4().hex, "line_id": line.id, "role": line.role, "text": line.text,
            "at_ms": elapsed, "kind": "actor" if reading is not None else "partner",
            "reading": reading, "matched": matched,
            "hint": room["hints"].get(line.id, line.hint) if reading is None else None,
        }
        events.append(event)
        if len(events) == len(self.script_for(room).scene(room["scene"]).lines):
            take["status"] = "finished"
        sync_redraft(room)
        return event

    def apply(self, room, action, data):
        current = room["takes"][-1]
        if action == "pause" and current["status"] == "active":
            current.update(status="paused", paused_at=self.clock())
        elif action == "resume" and current["status"] == "paused":
            current["paused_total"] += max(0, self.clock() - current["paused_at"])
            current.update(status="active", paused_at=None)
        elif action == "restart":
            if current["status"] != "finished":
                current["status"] = "archived"
            room["takes"].append(self.new_take(current["number"] + 1))
        elif action == "hint":
            line = self.script_for(room).scene(room["scene"]).line(data.get("line_id"))
            hint = data.get("hint")
            if line.role == room["role"] or not isinstance(hint, str) or len(hint) > 180:
                raise ValueError("仅可修订对手提示，长度最多 180 字。")
            room["hints"][line.id] = hint.strip()
        elif action in {"confirm", "partner"}:
            key = data.get("line_id")
            redraft = redraft_view(room)
            if redraft and redraft["status"] == "waiting" and key in set(redraft.get("resume_line_ids", ())):
                pending = [gate for gate in redraft["gates"] if not gate["done"]]
                names = "、".join("「" + gate["text"] + "」" for gate in pending) or "新稿新增句"
                raise Conflict(
                    "新稿在目标交棒前多出的必要对手句尚未补完：" + names
                    + "。请先用现有接话入口完成标注的那一句，再放行接续。")
            ready = {line.id: line for line in self.available(room)}
            if key not in ready:
                raise Conflict("这句台词目前不能接。")
            line = ready[key]
            if action == "partner" and line.role != room["role"]:
                return self.append(room, line)
            if action == "confirm" and line.role == room["role"]:
                reading = data.get("reading")
                matches = {item["line_id"]: item for item in self.suggest(room, reading)}
                if key in matches:
                    return self.append(room, line, reading, matches[key])
            raise ValueError("请确认一个与选读片段相符的本角色候选，或播放当前的对手句。")
        else:
            raise Conflict("当前状态下不能执行此操作。")
        return None
