"""Spec coverage for carrying a designated old handoff into a new draft.

Scenarios from the task:
* old playback keeps the script actually used at that time (text, hint, audio);
* two same-text lines in the new draft are accepted only when the original
  handoff correspondence is unambiguous (context or explicit choice);
* an extra necessary partner line before the target is marked by line id and
  blocks release until THAT line is completed; completing a same-text line
  elsewhere never clears the gate;
* the saved-as redraft is a separate room that keeps using the existing
  suggest/confirm/partner entry points; old rounds stay openable.
"""

import json
import re
import unittest

import test_practice
from practiceturn.server import PACKAGE


BASE_SCRIPT = json.loads((PACKAGE / "data" / "show.json").read_text(encoding="utf-8"))


def gate_draft():
    """Insert one necessary partner beat before the rope reply and add a
    same-text twin in the clock branch (the identity trap)."""
    draft = json.loads(json.dumps(BASE_SCRIPT))
    jetty = draft["scenes"][0]
    lines = jetty["lines"]
    lines.insert(2, {
        "id": "rope-check", "role": "船工", "text": "绳结再勒紧一下。",
        "variants": ["再勒紧绳结"], "after": ["rope-down"], "hint": "绳结再勒紧一下。",
    })
    lines.append({
        "id": "rope-twin", "role": "报时员", "text": "绳结再勒紧一下。",
        "variants": [], "after": ["clock-start"], "hint": "",
    })
    for line in lines:
        if line["id"] == "rope-heard":
            line["after"] = ["rope-check"]
        if line["id"] == "rope-down":
            # The director rewrote the carried cue wording in the new draft.
            line["text"] = "绳子已经放下去了，慢一点。"
            line["hint"] = "绳子已经放下去了，慢一点。"
    return draft


def ambiguous_anchor_draft():
    """Two identical cue lines with new ids and identical context."""
    draft = json.loads(json.dumps(BASE_SCRIPT))
    jetty = draft["scenes"][0]
    kept = [line for line in jetty["lines"] if line["id"] != "rope-down"]
    for line in kept:
        if line["id"] == "rope-heard":
            line["after"] = ["cue-b"]
    kept.extend([
        {"id": "cue-a", "role": "船工", "text": "绳子已经放下了。",
         "variants": ["绳子放下了"], "after": ["lamp-in"], "hint": "绳子已经放下了。"},
        {"id": "cue-b", "role": "船工", "text": "绳子已经放下了。",
         "variants": ["绳子放下了"], "after": ["lamp-in"], "hint": "绳子已经放下了。"},
    ])
    jetty["lines"] = kept
    return draft


def duplicate_reply_draft():
    """Two identical reply lines with renamed ids but preserved cue chains."""
    draft = json.loads(json.dumps(BASE_SCRIPT))
    jetty = draft["scenes"][0]
    for line in jetty["lines"]:
        if line["id"] == "rope-heard":
            line["id"] = "reply-rope"
        elif line["id"] == "clock-heard":
            line["id"] = "reply-clock"
        elif line["id"] == "cross":
            line["after"] = ["reply-rope", "reply-clock"]
    return draft


class RedraftFlowTests(test_practice.HttpTests):
    def drive_old_to_rope_handoff(self):
        actor = self.action("confirm", line_id="lamp-in", reading="灯还亮吗")
        self.action("partner", line_id="clock-start")
        self.action("confirm", line_id="clock-heard", reading="我听见了")
        anchor = self.action("partner", line_id="rope-down")
        return actor, anchor

    def room_action(self, path, view, name, **fields):
        status, result = self.call(path + "/" + name,
                                   {"revision": view["revision"], **fields})
        self.assertEqual(status, 200, result)
        if name == "suggest":
            return view, result
        return result["room"], result["event"]

    def test_gate_marks_exact_line_and_identity_twin_does_not_release(self):
        actor, anchor = self.drive_old_to_rope_handoff()
        # A recording on the old actor event must survive the redraft.
        marker = b"RIFF-OLD-ACTOR-RECORDING"
        status, _ = self.call(self.path + "/audio/" + actor["id"], marker, "audio/wav")
        self.assertEqual(status, 200)

        draft = gate_draft()
        status, plan = self.call(self.path + "/redraft/plan",
                                 {"event_id": anchor["id"], "script": draft})
        self.assertEqual(status, 200, plan)
        self.assertEqual(plan["status"], "waiting")
        self.assertEqual(plan["handoff_line_id"], "rope-down")
        self.assertEqual(plan["target_line_id"], "rope-heard")
        self.assertEqual(plan["resume_line_ids"], ["rope-heard"])
        self.assertEqual([gate["line_id"] for gate in plan["gates"]], ["rope-check"])
        gate = plan["gates"][0]
        self.assertEqual(gate["text"], "绳结再勒紧一下。")
        self.assertEqual([twin["id"] for twin in gate["same_text_elsewhere"]], ["rope-twin"])
        self.assertEqual(plan["seed_line_ids"], ["lamp-in", "clock-start", "clock-heard", "rope-down"])

        status, created = self.call(self.path + "/redraft",
                                    {"event_id": anchor["id"], "script": draft})
        self.assertEqual(status, 201, created)
        new_room = created["room"]
        # Dual response shape: view fields at top level and nested envelope.
        self.assertEqual(created["id"], new_room["id"])
        # The saved-as room owns a fresh room primary key, never a line id
        # (a prior variable collision leaked the last seed line id here).
        self.assertRegex(new_room["id"], r"^[a-f0-9]{32}$")
        draft_line_ids = {line["id"] for scene in draft["scenes"] for line in scene["lines"]}
        self.assertNotIn(new_room["id"], draft_line_ids)
        self.assertEqual(created["plan"]["gates"][0]["line_id"], "rope-check")
        new_path = "/api/rooms/" + new_room["id"]
        self.assertNotEqual(new_room["id"], self.room["id"])
        self.assertEqual(new_room["redraft"]["status"], "waiting")
        self.assertFalse(new_room["redraft"]["gates"][0]["done"])
        # The new room owns the new draft snapshot (rewritten cue wording).
        new_rope = next(line for scene in new_room["script"]["scenes"] if scene["id"] == "jetty"
                        for line in scene["lines"] if line["id"] == "rope-down")
        self.assertEqual(new_rope["text"], "绳子已经放下去了，慢一点。")

        # Both the marked gate and its same-text twin are immediately playable.
        self.assertEqual({item["id"] for item in new_room["available"]},
                         {"rope-check", "rope-twin"})

        # Trying to pass the target before the gate is补完 is refused.
        status, blocked = self.call(new_path + "/confirm", {
            "revision": new_room["revision"], "line_id": "rope-heard", "reading": "我听见了"})
        self.assertEqual(status, 409)
        self.assertIn("绳结再勒紧一下", blocked["error"])

        # Completing the OTHER same-text occurrence is normal rehearsal but
        # must not clear the identity-bound gate.
        view, twin_event = self.room_action(new_path, new_room, "partner", line_id="rope-twin")
        self.assertEqual(twin_event["line_id"], "rope-twin")
        self.assertEqual(view["redraft"]["status"], "waiting")
        gate_view = next(g for g in view["redraft"]["gates"] if g["line_id"] == "rope-check")
        self.assertFalse(gate_view["done"])
        self.assertIsNone(gate_view["completed_event_id"])

        # Completing the exact marked line through the existing partner entry
        # releases the redraft.
        view, gate_event = self.room_action(new_path, view, "partner", line_id="rope-check")
        self.assertEqual(gate_event["line_id"], "rope-check")
        self.assertEqual(view["redraft"]["status"], "released")
        gate_view = next(g for g in view["redraft"]["gates"] if g["line_id"] == "rope-check")
        self.assertTrue(gate_view["done"])
        self.assertEqual(gate_view["completed_event_id"], gate_event["id"])

        # The saved-as rehearsal continues through the existing suggest/confirm
        # entry; the duplicate reply is now uniquely eligible.
        view, matches = self.room_action(new_path, view, "suggest", reading="我听见了")
        self.assertEqual([item["line_id"] for item in matches], ["rope-heard"])
        view, _ = self.room_action(new_path, view, "confirm",
                                   line_id="rope-heard", reading="我听见了")
        view, _ = self.room_action(new_path, view, "partner", line_id="cross")
        view, _ = self.room_action(new_path, view, "confirm",
                                   line_id="step", reading="我过来了")
        self.assertEqual(view["status"], "finished")

        # Old room and its recordings are still separately openable and show
        # the script as it was during the old rehearsal.
        status, listing = self.call("/api/rooms")
        summary = {room["id"]: room for room in listing["rooms"]}
        self.assertIn(self.room["id"], summary)
        self.assertIn(new_room["id"], summary)
        self.assertFalse(summary[self.room["id"]]["redraft"])
        self.assertTrue(summary[new_room["id"]]["redraft"])
        self.assertEqual(summary[new_room["id"]]["source_room_id"], self.room["id"])

        status, old_review = self.call(self.path + "/review")
        self.assertEqual(status, 200)
        entries = [entry for take in old_review for entry in take["entries"]]
        texts = [entry["text"] for entry in entries]
        self.assertIn("绳子已经放下了。", texts)
        self.assertNotIn("绳子已经放下去了，慢一点。", texts)
        self.assertNotIn("绳结再勒紧一下。", texts)
        old_rope = next(entry for entry in entries if entry["line_id"] == "rope-down")
        self.assertEqual(old_rope["hint"], "绳子已经放下了。")
        self.assertEqual(old_rope["audio"], "cue")

        status, old_audio = self.call(self.path + "/audio/" + actor["id"])
        self.assertEqual(status, 200)
        self.assertEqual(old_audio, marker)

        status, old_view = self.call(self.path)
        self.assertEqual(status, 200)
        self.assertIsNone(old_view["redraft"])
        self.assertEqual([item["id"] for item in old_view["available"]], ["rope-heard"])

        # The new room's own review carries the new-draft wording on its seed
        # events and its real new events.
        status, new_review = self.call(new_path + "/review")
        new_texts = [entry["text"] for take in new_review for entry in take["entries"]]
        self.assertIn("绳子已经放下去了，慢一点。", new_texts)
        self.assertIn("绳结再勒紧一下。", new_texts)

    def test_ambiguous_duplicate_anchor_is_refused_unless_target_named(self):
        _, anchor = self.drive_old_to_rope_handoff()
        draft = ambiguous_anchor_draft()

        status, plan = self.call("/api/redraft/plan", {
            "source_room_id": self.room["id"], "event_id": anchor["id"], "script": draft})
        self.assertEqual(status, 200, plan)
        self.assertEqual(plan["status"], "ambiguous")
        self.assertEqual({candidate["id"] for candidate in plan["anchor_match"]["candidates"]},
                         {"cue-a", "cue-b"})

        # Creating without a clear choice is a 409 carrying the candidate plan.
        status, blocked = self.call("/api/redraft", {
            "source_room_id": self.room["id"], "event_id": anchor["id"],
            "script_text": json.dumps(draft, ensure_ascii=False)})
        self.assertEqual(status, 409)
        self.assertEqual(blocked["code"], "ambiguous")
        self.assertEqual({candidate["id"] for candidate in blocked["plan"]["anchor_match"]["candidates"]},
                         {"cue-a", "cue-b"})
        _, listing = self.call("/api/rooms")
        self.assertEqual(len(listing["rooms"]), 1)

        # Naming the clearly positioned target resolves and creates the room.
        status, created = self.call("/api/redrafts", {
            "source_room_id": self.room["id"], "event_id": anchor["id"],
            "script": draft, "target_line_id": "cue-b"})
        self.assertEqual(status, 201, created)
        self.assertEqual(created["room"]["redraft"]["handoff_line_id"], "cue-b")
        self.assertEqual(created["room"]["redraft"]["target_line_id"], "rope-heard")
        self.assertRegex(created["room"]["id"], r"^[a-f0-9]{32}$")
        self.assertNotIn(created["room"]["id"], {"cue-a", "cue-b", "rope-down"})
        self.assertEqual(len(self.call("/api/rooms")[1]["rooms"]), 2)

    def test_context_chain_resolves_duplicate_reply_to_correct_branch(self):
        _, anchor = self.drive_old_to_rope_handoff()
        draft = duplicate_reply_draft()

        status, plan = self.call(self.path + "/redraft/plan",
                                 {"event_id": anchor["id"], "script": draft})
        self.assertEqual(status, 200, plan)
        self.assertEqual(plan["anchor_match"]["match_kind"], "id")
        self.assertEqual(plan["handoff_line_id"], "rope-down")
        self.assertEqual(plan["target_line_id"], "reply-rope")
        self.assertEqual(plan["resume_line_ids"], ["reply-rope"])
        self.assertEqual(plan["status"], "ready")
        self.assertEqual(plan["gates"], [])

        status, created = self.call(self.path + "/redraft",
                                    {"event_id": anchor["id"], "script": draft})
        self.assertEqual(status, 201, created)
        new_path = "/api/rooms/" + created["room"]["id"]
        self.assertRegex(created["room"]["id"], r"^[a-f0-9]{32}$")
        view = created["room"]
        # The clock-branch reply was carried as a seed; only the rope reply is
        # the live duplicate candidate.
        self.assertIn("reply-clock", view["completed"])
        self.assertEqual([item["id"] for item in view["available"]
                          if item["role"] == "灯塔员"], ["reply-rope"])

        view, matches = self.room_action(new_path, view, "suggest", reading="我听见了")
        self.assertEqual([item["line_id"] for item in matches], ["reply-rope"])
        view, _ = self.room_action(new_path, view, "confirm",
                                   line_id="reply-rope", reading="我听见了")
        view, _ = self.room_action(new_path, view, "partner", line_id="cross")
        view, _ = self.room_action(new_path, view, "confirm",
                                   line_id="step", reading="我过来了")
        self.assertEqual(view["status"], "finished")

    def test_invalid_new_draft_is_rejected(self):
        bad = json.loads(json.dumps(BASE_SCRIPT))
        bad["scenes"][0]["lines"][0]["after"] = ["step"]
        status, body = self.call(self.path + "/redraft/plan", {"script": bad})
        self.assertEqual(status, 400)
        self.assertIn("成环", body["error"])

    def test_anchor_unknown_event_is_404(self):
        draft = gate_draft()
        status, body = self.call(self.path + "/redraft/plan",
                                 {"event_id": "a" * 32, "script": draft})
        self.assertEqual(status, 404, body)


if __name__ == "__main__":
    unittest.main()
