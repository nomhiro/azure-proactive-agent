// 数秒ごとにチャネルを取り直し、画面にないメッセージとスレッドだけを足す。
// 承認カードだけは、取り直すたびに状態を見て、変わっていれば状態とボタンの部分を作り直す。
// 本文は textContent で入れる（エージェントとメンバーの文字列は信用しない）。
(function () {
  "use strict";
  var channel = document.getElementById("channel");
  var status = document.getElementById("status");
  var POLL_MS = 5000;

  function localTimes(root) {
    root.querySelectorAll("time[datetime]").forEach(function (t) {
      var d = new Date(t.getAttribute("datetime"));
      if (!isNaN(d)) { t.textContent = d.toLocaleString("ja-JP", { hour12: false }); }
    });
  }
  localTimes(document);
  if (!channel) { return; }

  var project = channel.getAttribute("data-project");

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) { e.className = cls; }
    if (text !== undefined) { e.textContent = text; }
    return e;
  }

  var STATE_LABELS = {
    pending: "承認待ち", approved: "承認済み（実行した）", rejected: "却下済み（実行していない）",
    expired: "期限切れ（実行していない）", unknown: "状態を読めない"
  };
  var RESEND_AFTER_MS = 30000;

  // channel.html の card マクロの .state の署名（approval.signature）と同じ式。
  function signature(a) { return a.state + "|" + a.denied + "|" + (a.my_denial || ""); }

  function fillState(box, a) {
    var s = box.querySelector(".state");
    s.className = "state " + a.state;
    s.textContent = STATE_LABELS[a.state] || a.state;
    if (a.state === "pending" && a.expires_at) {
      s.appendChild(document.createTextNode("（期限 "));
      var t = el("time");
      t.setAttribute("datetime", a.expires_at);
      s.appendChild(t);
      s.appendChild(document.createTextNode("）"));
      localTimes(s);
    }
    var notes = box.querySelector(".notes");
    notes.textContent = "";
    if (a.denied) {
      notes.appendChild(el("div", null, "ロールのない人の押下が " + a.denied + " 回あった（拒否済み。実行していない）"));
    }
    if (a.my_denial === "missing_role") {
      notes.appendChild(el("div", null, "あなたの押下は拒否された。あなたには " + a.approver_role + " のロールがない"));
    } else if (a.my_denial === "not_member") {
      notes.appendChild(el("div", null, "あなたの押下は拒否された。このプロジェクトのメンバーとして登録されていない"));
    }
    var actions = box.querySelector(".actions");
    actions.textContent = "";
    if (a.state === "pending") {
      [["approve", "承認する"], ["reject", "却下する"]].forEach(function (d) {
        var b = el("button", d[0], d[1]);
        b.type = "button";
        b.setAttribute("data-decision", d[0]);
        actions.appendChild(b);
      });
    }
    var result = el("span", "result");
    result.setAttribute("role", "status");
    actions.appendChild(result);
    box.setAttribute("data-sig", signature(a));
    box.removeAttribute("data-event-id");
    box.removeAttribute("data-event-decision");
  }

  function cardEl(m) {
    var a = m.approval;
    var box = el("div", "msg agent approval");
    box.setAttribute("data-id", m.id);
    box.setAttribute("data-suspension", a.suspension_id);
    box.setAttribute("data-call", a.call_id);
    var meta = el("div", "meta");
    meta.appendChild(el("span", "who", "エージェント（承認カード）"));
    var time = el("time");
    time.setAttribute("datetime", m.created_at);
    meta.appendChild(time);
    box.appendChild(meta);
    box.appendChild(el("div", "title", a.title));
    box.appendChild(el("div", "target", "対象: " + a.repo + "#" + a.number));
    box.appendChild(el("div", "role", "承認できるロール: " + a.approver_role));
    if (a.body !== null && a.body !== undefined) {
      box.appendChild(el("div", "label", "本文:"));
      box.appendChild(el("div", "text body", a.body));
    }
    if (a.assignees) { box.appendChild(el("div", "text assignees", "担当者: " + a.assignees.join(", "))); }
    box.appendChild(el("div", "state"));
    box.appendChild(el("div", "notes"));
    box.appendChild(el("div", "actions"));
    fillState(box, a);
    localTimes(box);
    return box;
  }

  function updateCard(box, a) {
    // 状態、拒否の回数、自分の拒否が変わったときだけ作り直す。押した直後のボタンと、再送のための
    // event_id は、変わるまで残す。
    if (box.getAttribute("data-sig") !== signature(a)) { fillState(box, a); }
  }

  function messageEl(m) {
    if (m.approval) { return cardEl(m); }
    var box = el("div", "msg " + m.kind + (m.mine ? " mine" : ""));
    box.setAttribute("data-id", m.id);
    var meta = el("div", "meta");
    meta.appendChild(el("span", "who", m.kind === "agent" ? "エージェント" : m.name));
    var time = el("time");
    time.setAttribute("datetime", m.created_at);
    meta.appendChild(time);
    box.appendChild(meta);
    box.appendChild(el("div", "text", m.text));
    localTimes(box);
    return box;
  }

  function threadEl(t) {
    var section = el("section", "thread");
    section.id = "t-" + t.id;
    section.setAttribute("data-thread", t.id);
    var h = el("h2", null, t.title + " ");
    h.appendChild(el("code", null, t.key));
    section.appendChild(h);
    section.appendChild(el("div", "messages"));
    var form = el("form", "reply");
    form.method = "post";
    form.action = "/p/" + encodeURIComponent(project) + "/threads/" + encodeURIComponent(t.id) + "/reply";
    var id = el("input");
    id.type = "hidden"; id.name = "message_id"; id.value = "cm-" + crypto.randomUUID();
    var ta = el("textarea");
    ta.name = "text"; ta.rows = 2; ta.maxLength = 4000; ta.required = true; ta.placeholder = "返信";
    form.appendChild(id);
    form.appendChild(ta);
    form.appendChild(el("button", null, "返信する"));
    section.appendChild(form);
    return section;
  }

  function render(threads) {
    var empty = channel.querySelector(".empty");
    if (empty && threads.length) { empty.remove(); }
    // 新しい順に並んでくる。画面にないスレッドは先頭に足し、あるスレッドの順番は動かさない。
    threads.slice().reverse().forEach(function (t) {
      var section = document.getElementById("t-" + t.id);
      if (!section) {
        section = threadEl(t);
        channel.insertBefore(section, channel.firstChild);
      }
      var box = section.querySelector(".messages");
      t.messages.forEach(function (m) {
        var existing = box.querySelector('[data-id="' + m.id + '"]');
        if (!existing) { box.appendChild(messageEl(m)); }
        else if (m.approval) { updateCard(existing, m.approval); }
      });
    });
  }

  // ---- 承認と却下 ----
  // 押したときの event_id（ap-<uuid>）は、カードに残す。送れなかったとき、同じ判断でもう一度押せば同じ
  // event_id で届き、二重にならない。判断を変えたとき、結果が出て状態が変わったときは新しくする。

  function say(box, text) { box.querySelector(".result").textContent = text; }

  function setBusy(box, busy) {
    box.querySelectorAll("button[data-decision]").forEach(function (b) { b.disabled = busy; });
  }

  function decide(box, decision) {
    if (box.getAttribute("data-event-decision") !== decision) {
      box.setAttribute("data-event-id", "ap-" + crypto.randomUUID());
      box.setAttribute("data-event-decision", decision);
    }
    var eventId = box.getAttribute("data-event-id");
    setBusy(box, true);
    say(box, "送っている…");
    fetch("/api/projects/" + encodeURIComponent(project) + "/approvals", {
      method: "POST",
      credentials: "same-origin",
      redirect: "error",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({
        event_id: eventId,
        suspension_id: box.getAttribute("data-suspension"),
        call_id: box.getAttribute("data-call"),
        decision: decision
      })
    }).then(function (r) {
      if (!r.ok) { throw new Error(String(r.status)); }
      say(box, (decision === "approve" ? "承認" : "却下") + "を送った。結果を待っている");
      // 結果（状態の変化、拒否の記録）が出れば、updateCard が作り直す。出なければ、しばらくして
      // 押し直せるようにする（新しい event_id で送る）。
      setTimeout(function () {
        if (box.getAttribute("data-event-id") === eventId) {
          box.removeAttribute("data-event-id");
          box.removeAttribute("data-event-decision");
          setBusy(box, false);
        }
      }, RESEND_AFTER_MS);
    }).catch(function (e) {
      setBusy(box, false);
      say(box, "送れなかった（" + e.message + "）。同じボタンをもう一度押すと、同じ要求を再送する");
    });
  }

  channel.addEventListener("click", function (ev) {
    var button = ev.target.closest ? ev.target.closest("button[data-decision]") : null;
    if (!button || button.disabled) { return; }
    var box = button.closest(".approval");
    if (box) { decide(box, button.getAttribute("data-decision")); }
  });

  function poll() {
    if (document.hidden) { return; }
    fetch("/api/projects/" + encodeURIComponent(project) + "/channel", {
      credentials: "same-origin", headers: { Accept: "application/json" }, redirect: "error"
    }).then(function (r) {
      if (!r.ok) { throw new Error(String(r.status)); }
      return r.json();
    }).then(function (threads) {
      render(threads);
      status.textContent = "";
    }).catch(function () {
      status.textContent = "更新できない。サインインが切れたときは、ページを再読み込みする。";
    });
  }
  setInterval(poll, POLL_MS);
  document.addEventListener("visibilitychange", poll);
})();
