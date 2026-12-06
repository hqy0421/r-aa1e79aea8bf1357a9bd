"""Carry a designated old handoff into a revised script draft.

A redraft is a *new* room (另存的复排) that owns its own script snapshot.
The source room, its takes and its recordings are never modified, so old
playback keeps showing the script actually used at the time.

The correspondence rules implemented here are the product contract:

* A designated old handoff is matched to a line in the new draft by stable
  line id first, then identical spoken words, then structural context
  (prerequisite chains and same-text sibling position).
* When the new draft has several same-text lines and context cannot pick one
  unambiguously, the plan is ``ambiguous``.  No redraft is created unless the
  caller explicitly names ``target_line_id``.
* New lines that sit before the matched resume target without a counterpart
  in the old prefix are marked as gates (新增的必要对手词).  A gate is
  tracked by *line id*: completing a different line that merely shares the
  same text never clears it.  The redraft stays ``waiting`` until every gate
  line has an event in the new take.
"""

from difflib import SequenceMatcher
from uuid import uuid4

from .rehearsal.adapter import normalize
from .scriptbook.script import Script


def words(text):
    """Identity key for “same line text”; punctuation/whitespace/case ignored."""
    return normalize(text or "")


def line_view(line):
    return {
        "id": line.id,
        "role": line.role,
        "text": line.text,
        "variants": list(line.variants),
        "after": list(line.after),
        "hint": line.hint,
    }


def ancestor_distances(scene, line_id):
    """Map every prerequisite reachable through ``after`` to its BFS distance."""
    distances = {line_id: 0}
    frontier = [line_id]
    while frontier:
        following = []
        for current in frontier:
            for prerequisite in scene.line(current).after:
                if prerequisite not in distances:
                    distances[prerequisite] = distances[current] + 1
                    following.append(prerequisite)
        frontier = following
    return distances


def text_ratio(left, right):
    return SequenceMatcher(None, words(left), words(right), autojunk=False).ratio()


def same_text_siblings(scene, line):
    group = [item for item in scene.lines if words(item.text) == words(line.text)]
    index = next(i for i, item in enumerate(group) if item.id == line.id)
    return index, len(group)


def context_score(old_scene, old_line, new_scene, candidate):
    """How strongly a new same-text line is the same handoff beat.

    Signals: carried line ids in the prerequisite chain, similarity of the
    prerequisite wording, role, and the ordinal position among same-text
    siblings.  Returns ``(score, detail)`` with score in [0, 1].
    """
    old_ancestors = set(ancestor_distances(old_scene, old_line.id)) - {old_line.id}
    new_ancestors = set(ancestor_distances(new_scene, candidate.id)) - {candidate.id}
    if old_ancestors:
        id_chain = len(old_ancestors & new_ancestors) / len(old_ancestors)
    else:
        id_chain = 1.0 if not new_ancestors else 0.0

    old_anc_lines = [old_scene.line(key) for key in old_ancestors]
    new_anc_lines = [new_scene.line(key) for key in new_ancestors]
    text_scores = []
    for old_anc in old_anc_lines:
        if new_anc_lines:
            text_scores.append(max(text_ratio(old_anc.text, new_anc.text)
                                   for new_anc in new_anc_lines))
    text_chain = sum(text_scores) / len(text_scores) if text_scores else 1.0

    role_match = old_line.role == candidate.role
    old_index, old_count = same_text_siblings(old_scene, old_line)
    new_index, new_count = same_text_siblings(new_scene, candidate)
    if old_count == new_count and old_index == new_index:
        position = 1.0
    else:
        position = max(0.0, 1 - abs(old_index - new_index) / max(old_count, new_count, 1))

    score = round(0.45 * id_chain + 0.30 * text_chain
                  + 0.10 * (1.0 if role_match else 0.0) + 0.15 * position, 3)
    detail = {
        "id_chain": round(id_chain, 3),
        "text_chain": round(text_chain, 3),
        "role_match": bool(role_match),
        "same_text_position": [old_index + 1, old_count, new_index + 1, new_count],
    }
    return score, detail


def candidate_view(line, score=None, detail=None, reason=None):
    view = line_view(line)
    if score is not None:
        view["score"] = score
    if detail is not None:
        view["context"] = detail
    if reason is not None:
        view["reason"] = reason
    return view


def match_correspondence(old_scene, old_line, new_scene, explicit_id=None):
    """Match one old line to its new-draft counterpart.

    Returns a dict with ``status`` in ``clear|ambiguous|unmatched`` and the
    chosen ``target`` (line view) when clear.
    """
    if explicit_id:
        target = new_scene.line(explicit_id)
        return {
            "status": "clear", "match_kind": "explicit",
            "target": candidate_view(target, 1.0, reason="调用方明确指定的目标句"),
            "candidates": [candidate_view(target, 1.0, reason="explicit")],
        }

    # Stable ids identify the same beat even when the wording was revised.
    same_id = next((line for line in new_scene.lines if line.id == old_line.id), None)
    if same_id is not None:
        return {
            "status": "clear", "match_kind": "id",
            "target": candidate_view(same_id, 1.0, reason="台词编号沿用"),
            "candidates": [candidate_view(same_id, 1.0, reason="id")],
        }

    twins = [line for line in new_scene.lines if words(line.text) == words(old_line.text)]
    if not twins:
        return {"status": "unmatched", "match_kind": None, "target": None, "candidates": []}

    if len(twins) == 1:
        score, detail = context_score(old_scene, old_line, new_scene, twins[0])
        return {
            "status": "clear", "match_kind": "text-unique",
            "target": candidate_view(twins[0], score, detail, "新稿中同文台词唯一"),
            "candidates": [candidate_view(twins[0], score, detail)],
        }

    scored = []
    for candidate in twins:
        score, detail = context_score(old_scene, old_line, new_scene, candidate)
        scored.append((candidate, score, detail))
    scored.sort(key=lambda row: -row[1])
    best_line, best_score, best_detail = scored[0]
    runner_up_score = scored[1][1]
    candidates = [candidate_view(line, score, detail) for line, score, detail in scored]

    # A context winner must be both reasonably supported and visibly ahead.
    if best_score >= 0.60 and best_score - runner_up_score >= 0.15:
        return {
            "status": "clear", "match_kind": "context",
            "target": candidate_view(best_line, best_score, best_detail,
                                     "由前后接话链与同文位置明确对应"),
            "candidates": candidates,
        }
    return {
        "status": "ambiguous", "match_kind": None, "target": None,
        "candidates": candidates,
        "reason": "新稿中有多句同文台词，上下文不足以唯一对应原交棒。",
    }


def _anchor_dict(take, event, line, prefix, by):
    return {
        "take_number": take["number"],
        "event_id": event["id"] if event is not None else None,
        "by": by,
        "kind": event["kind"] if event is not None else None,
        "at_ms": event["at_ms"] if event is not None else None,
        "line_id": line.id,
        "role": line.role,
        "text": line.text,
        "hint": (event.get("hint") if event is not None else None) or line.hint,
        "prefix": [
            {"event_id": item["id"], "line_id": item["line_id"], "kind": item["kind"],
             "reading": item.get("reading"), "matched": item.get("matched"),
             "hint": item.get("hint")}
            for item in prefix
        ],
    }


def resolve_anchor(room, scene, event_id=None, line_id=None, take_number=None):
    """Resolve the designated handoff inside an old room's takes."""
    takes = room["takes"]
    if event_id:
        for take in takes:
            for index, event in enumerate(take["events"]):
                if event["id"] == event_id:
                    line = scene.line(event["line_id"])
                    return _anchor_dict(take, event, line, take["events"][:index + 1], "event")
        raise KeyError(event_id)

    if take_number is not None:
        take = next((item for item in takes if item["number"] == take_number), None)
        if take is None:
            raise ValueError("找不到指定的旧轮次。")
    else:
        take = takes[-1]

    if line_id:
        line = scene.line(line_id)
        indexes = [index for index, event in enumerate(take["events"])
                   if event["line_id"] == line_id]
        if indexes:
            index = indexes[-1]
            event = take["events"][index]
            return _anchor_dict(take, event, line, take["events"][:index + 1], "event-line")
        return _anchor_dict(take, None, line, list(take["events"]), "line")

    if not take["events"]:
        raise ValueError("旧轮次还没有任何交棒记录，请先在旧排练中走到一个交棒点。")
    event = take["events"][-1]
    line = scene.line(event["line_id"])
    return _anchor_dict(take, event, line, list(take["events"]), "last")


def _twins_in_scene(scene, line):
    return [line_view(item) for item in scene.lines
            if item.id != line.id and words(item.text) == words(line.text)]


def plan_redraft(source_room, new_public, *, old_script=None, event_id=None,
                 line_id=None, take_number=None, target_line_id=None):
    """Analyze carrying the source handoff into a new script document.

    The returned plan is JSON-serializable.  ``status`` is one of
    ``ambiguous`` / ``unmatched`` (creation must be refused), or
    ``waiting`` / ``ready`` (a redraft room may be built; ``gates`` lists the
    exact added lines that must be completed first).
    """
    if old_script is None:
        snapshot = source_room.get("script")
        if snapshot is None:
            raise ValueError("旧排练没有剧本快照，无法核对当时剧本。")
        old_script = Script.from_public(snapshot)
    new_script = Script.from_public(new_public)

    scene_id = source_room["scene"]
    if scene_id not in new_script.scenes:
        raise ValueError("新稿中没有旧排练所在场次「%s」。" % scene_id)
    old_scene = old_script.scene(scene_id)
    new_scene = new_script.scene(scene_id)
    if not any(item.role == source_room["role"] for item in new_scene.lines):
        raise ValueError("新稿该场没有角色「%s」。" % source_room["role"])

    anchor = resolve_anchor(source_room, old_scene, event_id, line_id, take_number)
    anchor_line = old_scene.line(anchor["line_id"])
    anchor_match = match_correspondence(old_scene, anchor_line, new_scene, target_line_id)

    plan = {
        "status": "ambiguous",
        "code": "ambiguous",
        "source_room_id": source_room["id"],
        "scene": scene_id,
        "role": source_room["role"],
        "anchor": anchor,
        "anchor_match": anchor_match,
        "handoff_line_id": anchor_match["target"]["id"] if anchor_match["status"] == "clear" else None,
        "target_line_id": None,
        "focus_line_id": None,
        "resume_line_ids": [],
        "mapping": [],
        "gates": [],
        # Convenience aliases for callers that prefer another vocabulary.
        "prerequisites": [],
        "added_lines": [],
        "blockers": [],
        "seed_line_ids": [],
    }

    if anchor_match["status"] == "ambiguous":
        plan["status"] = "ambiguous"
        plan["code"] = "ambiguous"
        return plan
    if anchor_match["status"] == "unmatched":
        plan["status"] = "unmatched"
        plan["code"] = "unmatched"
        plan["error"] = "新稿中找不到与原交棒同文或同编号的台词。"
        return plan

    handoff = new_scene.line(anchor_match["target"]["id"])

    # The lines the rehearsing role answers with after this handoff are the
    # actual resume target(s).  The designated cue uniquely identifies which
    # same-text reply branch is meant.
    successor_old = [item for item in old_scene.lines if anchor_line.id in item.after]
    own_successors = [item for item in successor_old if item.role == source_room["role"]]
    resume_old = own_successors or successor_old

    resume_matches = []
    for old_line in resume_old:
        match = match_correspondence(old_scene, old_line, new_scene)
        if match["status"] == "clear":
            resume_matches.append((old_line, match))

    if len(resume_matches) == 1:
        focus_id = resume_matches[0][1]["target"]["id"]
        resume_ids = [focus_id]
    elif resume_matches:
        focus_id = handoff.id
        resume_ids = [match["target"]["id"] for _, match in resume_matches]
    else:
        focus_id = handoff.id
        resume_ids = [handoff.id]

    focus = new_scene.line(focus_id)
    scope_ids = set(ancestor_distances(new_scene, focus_id))
    focus_ordinal = next(index for index, item in enumerate(new_scene.lines)
                         if item.id == focus_id)
    for index, item in enumerate(new_scene.lines):
        if index <= focus_ordinal:
            scope_ids.add(item.id)

    # Best-effort correspondence for every line carried in the old prefix.
    prefix_events = anchor["prefix"]
    mapping = []
    mapped_new_ids = set()
    mapped_pairs = set()

    def remember_mapping(old_id, new_id, kind, old_text=None, new_text=None):
        key = (old_id, new_id)
        if key in mapped_pairs:
            return
        mapped_pairs.add(key)
        mapping.append({"old_line_id": old_id, "new_line_id": new_id, "match_kind": kind,
                       "old_text": old_text or old_scene.line(old_id).text,
                       "new_text": new_scene.line(new_id).text})
        mapped_new_ids.add(new_id)

    seen_old = set()
    for ref in prefix_events:
        old_id = ref["line_id"]
        if old_id in seen_old:
            continue
        seen_old.add(old_id)
        old_line = old_scene.line(old_id)
        match = match_correspondence(old_scene, old_line, new_scene)
        if match["status"] == "clear":
            remember_mapping(old_id, match["target"]["id"], match["match_kind"])

    # The designated handoff is carried even if its event ref was the anchor.
    if anchor["event_id"] is not None:
        remember_mapping(anchor_line.id, handoff.id, anchor_match["match_kind"],
                         anchor_line.text, handoff.text)

    # The resume targets are structural counterparts of the old successor
    # lines (the next 接话 points), not “added before the target” gates.
    for old_line, match in resume_matches:
        remember_mapping(old_line.id, match["target"]["id"], match["match_kind"],
                         old_line.text, match["target"]["text"])

    gates = []
    for line in new_scene.lines:
        if line.id not in scope_ids or line.id in mapped_new_ids:
            continue
        gates.append({
            "line_id": line.id,
            "role": line.role,
            "text": line.text,
            "hint": line.hint,
            "after": list(line.after),
            "reason": "新稿在目标交棒前多出的必要台词，需在复排中按本句补完。",
            "same_text_elsewhere": _twins_in_scene(new_scene, line),
        })

    mapping_by_old = {row["old_line_id"]: row["new_line_id"] for row in mapping}
    seed_line_ids = []
    for ref in prefix_events:
        new_id = mapping_by_old.get(ref["line_id"])
        if new_id and new_id not in seed_line_ids:
            seed_line_ids.append(new_id)

    plan.update({
        "status": "waiting" if gates else "ready",
        "code": "waiting" if gates else "ready",
        "handoff_line_id": handoff.id,
        "target_line_id": focus_id,
        "focus_line_id": focus_id,
        "resume_line_ids": resume_ids,
        "mapping": mapping,
        "gates": gates,
        "prerequisites": gates,
        "added_lines": gates,
        "blockers": gates,
        "seed_line_ids": seed_line_ids,
    })
    return plan


def redraft_view(room):
    """Live redraft status with gate completion computed from actual events."""
    descriptor = room.get("redraft")
    if not descriptor:
        return None
    completed_event = {}
    completed_lines = set()
    for take in room["takes"]:
        for event in take["events"]:
            completed_lines.add(event["line_id"])
            completed_event.setdefault(event["line_id"], event["id"])

    gates = []
    for gate in descriptor.get("gates", []):
        done = gate["line_id"] in completed_lines
        gates.append({**gate, "done": done,
                      "completed_event_id": completed_event.get(gate["line_id"])})
    status = "released" if all(gate["done"] for gate in gates) else "waiting"
    return {**descriptor, "status": status, "gates": gates}


def sync_redraft(room):
    """Persist the computed gate status back onto the room descriptor."""
    view = redraft_view(room)
    if view is not None:
        room["redraft"]["status"] = view["status"]
        for stored, live in zip(room["redraft"].get("gates", []), view["gates"]):
            stored["done"] = live["done"]
            stored["completed_event_id"] = live["completed_event_id"]
    return room


def build_redraft_room(source_room, plan, new_public, old_script, now_ms, new_id=None):
    """Create the persisted new room (另存的复排) with its own script snapshot."""
    scene_id = plan["scene"]
    old_scene = old_script.scene(scene_id)
    new_script = Script.from_public(new_public)
    new_scene = new_script.scene(scene_id)

    anchor = resolve_anchor(
        source_room, old_scene,
        event_id=plan["anchor"].get("event_id"),
        line_id=plan["anchor"].get("line_id") if plan["anchor"].get("event_id") is None else None,
        take_number=plan["anchor"].get("take_number"),
    )
    mapping = {row["old_line_id"]: row["new_line_id"] for row in plan["mapping"]}
    # The room id must stay a fresh room identifier; the seed loop below reuses
    # a local named like the optional ``new_id`` parameter, so capture the
    # room id up front to avoid leaking a line id into the room primary key.
    room_id = new_id or uuid4().hex
    seed_events = []
    seeded_new_ids = set()
    # Only beats actually performed in the old prefix are carried as seed
    # events; the resume target itself stays uncompleted for the new round.
    for ref in anchor["prefix"]:
        old_id = ref["line_id"]
        seed_new_id = mapping.get(old_id)
        if not seed_new_id or seed_new_id in seeded_new_ids:
            continue
        seeded_new_ids.add(seed_new_id)
        line = new_scene.line(seed_new_id)
        is_actor = line.role == source_room["role"]
        seed_events.append({
            "id": uuid4().hex,
            "line_id": line.id,
            "role": line.role,
            "text": line.text,
            "at_ms": (len(seed_events) + 1) * 1200,
            "kind": "actor" if is_actor else "partner",
            "reading": ref.get("reading") if is_actor else None,
            "matched": ref.get("matched") if is_actor else None,
            "hint": None if is_actor else line.hint,
            "seed": True,
            "carried": {
                "source_room_id": source_room["id"],
                "take_number": anchor["take_number"],
                "source_event_id": ref["event_id"],
                "source_line_id": old_id,
            },
        })

    descriptor = {
        "kind": "redraft",
        "source_room_id": source_room["id"],
        "source_take": anchor["take_number"],
        "source_event_id": anchor["event_id"],
        "anchor": {
            "take_number": anchor["take_number"],
            "event_id": anchor["event_id"],
            "line_id": anchor["line_id"],
            "role": anchor["role"],
            "text": anchor["text"],
        },
        "match_kind": plan["anchor_match"].get("match_kind"),
        "handoff_line_id": plan["handoff_line_id"],
        "target_line_id": plan["target_line_id"],
        "resume_line_ids": list(plan["resume_line_ids"]),
        "mapping": plan["mapping"],
        "gates": [dict(gate) for gate in plan["gates"]],
        "created_ms": now_ms,
    }
    room = {
        "id": room_id,
        "scene": scene_id,
        "role": source_room["role"],
        "revision": 0,
        "hints": {},
        "script": new_public,
        "redraft": descriptor,
        "takes": [{
            "number": 1,
            "status": "active",
            "started": now_ms,
            "paused_at": None,
            "paused_total": 0,
            "events": seed_events,
        }],
    }
    sync_redraft(room)
    return room


def room_summary(room):
    latest = room["takes"][-1]
    descriptor = room.get("redraft") or {}
    return {
        "id": room["id"],
        "scene": room["scene"],
        "role": room["role"],
        "revision": room["revision"],
        "takes": len(room["takes"]),
        "status": latest["status"],
        "events": sum(len(take["events"]) for take in room["takes"]),
        "redraft": bool(room.get("redraft")),
        "source_room_id": descriptor.get("source_room_id"),
        "redraft_status": (redraft_view(room) or {}).get("status"),
    }
