/* 新稿复排向导：从旧排练的指定交棒对应到新稿，另存为独立复排房间。
 * 向导只负责分析与创建；创建后的复排沿用 app.js 的现有接话入口。 */

import { button, make } from "./production.js";

const STATUS_LABELS = { active: "进行中", paused: "已暂停", finished: "已排完", archived: "已封存" };
const MATCH_LABELS = {
  id: "台词编号沿用（明确对应）",
  explicit: "已指定目标句",
  "text-unique": "新稿同文唯一",
  context: "按接话链与同文位置明确对应",
};

let lastPlan = null;
let choiceOverride = null;

function byId(id) {
  return document.getElementById(id);
}

function option(value, text, selected = false) {
  return new Option(text, value, false, selected);
}

function renderPlanResult(plan, { onChooseTarget, onCreate }) {
  const box = byId("rd-plan-result");
  box.replaceChildren();
  byId("rd-create-row").hidden = true;

  if (plan.status === "ambiguous") {
    const warn = make("div", null, { class: "rd-plan-box rd-ambiguous", role: "alert" });
    warn.append(make("strong", "新稿有两句相同台词，无法明确对应原交棒。"));
    warn.append(make("p", plan.anchor_match.reason || "请根据各自的接话位置指定真正对应的那一句。"));
    const select = make("select", null, { id: "rd-target-choice", "aria-label": "选择明确对应的新稿目标句" });
    for (const candidate of plan.anchor_match.candidates) {
      const position = candidate.after.length ? "接在 " + candidate.after.join("、") + " 后" : "场首句";
      const score = candidate.score == null ? "" : " · 对应分 " + Math.round(candidate.score * 100) + "%";
      select.append(option(candidate.id, candidate.id + " · " + candidate.role + " · " + candidate.text + "（" + position + score + "）"));
    }
    warn.append(select);
    warn.append(button("指定这句并重新分析", () => onChooseTarget(select.value)));
    box.append(warn);
    return;
  }

  if (plan.status === "unmatched") {
    const warn = make("div", null, { class: "rd-plan-box rd-ambiguous", role: "alert" });
    warn.append(make("strong", "没有找到对应交棒。"));
    warn.append(make("p", plan.error || "新稿中没有与旧交棒同文或同编号的台词。"));
    box.append(warn);
    return;
  }

  const summary = make("div", null, { class: "rd-plan-box rd-resolved" });
  const anchor = plan.anchor;
  summary.append(make("strong",
    "对应成立：旧第 " + anchor.take_number + " 遍交棒 " + anchor.line_id +
    "「" + anchor.text + "」 → 新稿 " + plan.handoff_line_id +
    "（" + (MATCH_LABELS[plan.anchor_match.match_kind] || plan.anchor_match.match_kind) + "）"));
  summary.append(make("p", "接续目标：" + plan.target_line_id +
    (plan.resume_line_ids.length > 1 ? "（同时锁定 " + plan.resume_line_ids.join("、") + "）" : "")));

  if (plan.gates.length) {
    const gateTitle = make("p", null, { class: "rd-gate-title" });
    gateTitle.append(document.createTextNode("目标点前新增 " + plan.gates.length + " 句必要对手词，已按台词编号标出；补完这一句之前不会放行："));
    summary.append(gateTitle);
    for (const gate of plan.gates) {
      const card = make("div", null, { class: "rd-gate-card", role: "status" });
      card.append(make("strong", "⚠ 待补完 · " + gate.role + " · " + gate.line_id));
      const gateTextRow = make("div", null, { class: "rd-gate-text" });
      gateTextRow.textContent = "「" + gate.text + "」";
      card.append(gateTextRow);
      card.append(make("small", "另存后请在“对手接话”中播放这一句（或按角色选读确认）；完成认定只认编号 " + gate.line_id + " 的事件。"));
      if (gate.same_text_elsewhere && gate.same_text_elsewhere.length) {
        const twins = make("small", null, { class: "rd-twin-note" });
        twins.textContent = "新稿另有同文句：" + gate.same_text_elsewhere
          .map(item => item.id + "（" + item.role + "）").join("、") + "；完成那一处不会算作本句补完。";
        card.append(twins);
      }
      summary.append(card);
    }
  } else {
    summary.append(make("p", "目标点前没有未承接的新增台词，可直接另存接续。"));
  }

  if (plan.mapping.length) {
    const details = make("details", null, { class: "rd-mapping" });
    details.append(make("summary", "查看承接对应关系（" + plan.mapping.length + " 句）"));
    const list = make("ol");
    for (const row of plan.mapping) {
      const item = make("li");
      item.textContent = row.old_line_id + " → " + row.new_line_id + "（" + MATCH_LABELS[row.match_kind] || row.match_kind + "）";
      list.append(item);
    }
    details.append(list);
    summary.append(details);
  }

  box.append(summary);
  const createRow = byId("rd-create-row");
  createRow.hidden = false;
  byId("rd-create").onclick = () => onCreate(plan);
}

async function loadRoomOptions(request) {
  const data = await request("/api/rooms");
  const rooms = data.rooms || [];
  const wizardSelect = byId("rd-room");
  const openSelect = byId("rd-open");
  const previousWizard = wizardSelect.value;
  const previousOpen = openSelect.value;
  const items = rooms.map(room => [
    room.id,
    room.scene + " · " + room.role + " · " + room.takes + " 轮 · " +
    (STATUS_LABELS[room.status] || room.status) + (room.redraft ? " · 新稿复排" : ""),
  ]);
  wizardSelect.replaceChildren(...items.map(([value, text]) => option(value, text)));
  openSelect.replaceChildren(...items.map(([value, text]) => option(value, text)));
  if (rooms.some(room => room.id === previousWizard)) wizardSelect.value = previousWizard;
  if (rooms.some(room => room.id === previousOpen)) openSelect.value = previousOpen;
  return rooms;
}

async function loadAnchors(request, roomId) {
  const select = byId("rd-anchor");
  select.replaceChildren();
  if (!roomId) {
    select.append(option("", "请先选择旧排练"));
    return;
  }
  const takes = await request("/api/rooms/" + roomId + "/review");
  let defaultEvent = "";
  const defaultTake = takes[takes.length - 1];
  for (const take of takes) {
    const group = document.createElement("optgroup");
    group.label = "第 " + take.number + " 遍 · " + (STATUS_LABELS[take.status] || take.status);
    for (const entry of take.entries) {
      const label = (entry.at_ms / 1000).toFixed(1) + " 秒 · " + entry.role + " · " +
        entry.line_id + " · " + entry.text + (entry.kind === "partner" ? "（对手交棒）" : "（演员接话）");
      group.append(option(entry.id, label));
      if (defaultTake && take.number === defaultTake.number && entry.kind === "partner") {
        defaultEvent = entry.id;
      }
    }
    select.append(group);
  }
  if (!select.options.length) select.append(option("", "该轮次还没有交棒记录"));
  if (defaultEvent) select.value = defaultEvent;
}

function draftPayload() {
  const text = byId("rd-script").value.trim();
  if (!text) throw new Error("请粘贴或载入导演的新稿 JSON。");
  try {
    JSON.parse(text);
  } catch (error) {
    throw new Error("新稿 JSON 无法解析：" + error.message);
  }
  return { script_text: text };
}

export function setupRedraft({ request, openRoom, notify }) {
  const wizard = byId("redraft-wizard");
  if (!wizard) return;

  const refresh = async () => {
    try {
      await loadRoomOptions(request);
      await loadAnchors(request, byId("rd-room").value);
    } catch (error) {
      notify(error.message);
    }
  };

  byId("rd-room").addEventListener("change", () => {
    choiceOverride = null;
    loadAnchors(request, byId("rd-room").value).catch(error => notify(error.message));
  });

  byId("rd-file").addEventListener("click", () => byId("rd-file-input").click());
  byId("rd-file-input").addEventListener("change", async event => {
    const file = event.target.files?.[0];
    if (!file) return;
    try {
      byId("rd-script").value = await file.text();
      notify("已载入新稿文件 " + file.name + "，请分析对应。");
    } catch (error) {
      notify("读取新稿文件失败：" + error.message);
    } finally {
      event.target.value = "";
    }
  });

  byId("rd-plan").addEventListener("click", async () => {
    try {
      const payload = draftPayload();
      const sourceId = byId("rd-room").value;
      if (!sourceId) throw new Error("请选择旧排练。");
      const body = {
        ...payload,
        event_id: byId("rd-anchor").value || null,
        target_line_id: choiceOverride,
      };
      lastPlan = await request("/api/rooms/" + sourceId + "/redraft/plan", body);
      renderPlanResult(lastPlan, {
        onChooseTarget: async targetId => {
          choiceOverride = targetId;
          const plan = await request("/api/rooms/" + sourceId + "/redraft/plan", {
            ...payload, event_id: byId("rd-anchor").value || null, target_line_id: targetId,
          });
          lastPlan = plan;
          renderPlanResult(plan, {
            onChooseTarget: () => {},
            onCreate: target => createRedraft(target),
          });
        },
        onCreate: plan => createRedraft(plan),
      });
      notify(lastPlan.status === "ambiguous"
        ? "存在同文歧义，请指定明确对应的目标句。"
        : lastPlan.gates.length
          ? "已标出 " + lastPlan.gates.length + " 句新增前置对手词，补完后才放行。"
          : "对应明确，可以另存复排。");
    } catch (error) {
      notify(error.message);
    }
  });

  async function createRedraft(plan) {
    try {
      const payload = draftPayload();
      const sourceId = byId("rd-room").value;
      const result = await request("/api/rooms/" + sourceId + "/redraft", {
        ...payload,
        event_id: byId("rd-anchor").value || null,
        target_line_id: choiceOverride || plan.anchor_match?.target?.id || null,
      });
      const next = result.room ?? result;
      lastPlan = null;
      choiceOverride = null;
      await loadRoomOptions(request);
      notify("已另存新稿复排，从指定交棒接着走现有接话入口。");
      await openRoom(next.id);
    } catch (error) {
      if (error.status === 409 && error.plan) {
        lastPlan = error.plan;
        renderPlanResult(error.plan, {
          onChooseTarget: async targetId => {
            choiceOverride = targetId;
            byId("rd-plan").click();
          },
          onCreate: current => createRedraft(current),
        });
      }
      notify(error.message);
    }
  }

  byId("rd-open-btn").addEventListener("click", async () => {
    const id = byId("rd-open").value;
    if (!id) return;
    await openRoom(id);
    notify("已单独打开该排练；其轮次与录音仍在历次回听中。");
  });

  wizard.addEventListener("toggle", () => {
    if (wizard.open) refresh();
  });

  refresh();
  return { refresh };
}

export function renderRedraftBanner(container, room, openRoom) {
  container.replaceChildren();
  const redraft = room?.redraft;
  if (!redraft) {
    container.hidden = true;
    return;
  }
  container.hidden = false;
  const waiting = redraft.status === "waiting";
  const box = make("div", null, { class: "redraft-banner " + (waiting ? "is-waiting" : "is-released") });
  box.append(make("strong", waiting ? "新稿复排 · 新增句待补完" : "新稿复排 · 已放行接续"));
  const meta = make("p", null, { class: "rd-banner-meta" });
  meta.textContent = "承接旧排练 " + String(redraft.source_room_id).slice(0, 8) + "… · 旧第 " +
    redraft.source_take + " 遍交棒 " + (redraft.anchor?.line_id || "—") +
    " → 新稿目标 " + redraft.target_line_id;
  box.append(meta);
  for (const gate of redraft.gates || []) {
    const row = make("div", null, { class: "rd-gate-row " + (gate.done ? "is-done" : "is-pending") });
    const mark = document.createElement("span");
    mark.className = "rd-gate-mark";
    mark.textContent = gate.done ? "✓" : "⚠";
    const body = make("span");
    body.append(document.createTextNode((gate.done ? "已补完 " : "待补完 ") +
      gate.role + " · " + gate.line_id + " · 「" + gate.text + "」"));
    if (!gate.done) {
      body.append(make("small", " 请用下方现有“对手接话/我的台词”入口完成此编号句；另一处同文不算。"));
    }
    row.append(mark, body);
    box.append(row);
  }
  const actions = make("div", null, { class: "rd-banner-actions" });
  actions.append(button("打开旧轮次与录音", () => openRoom(redraft.source_room_id)));
  box.append(actions);
  container.append(box);
}
