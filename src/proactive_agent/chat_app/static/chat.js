// 数秒ごとにチャネルを取り直し、画面にないメッセージとスレッドだけを足す。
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

  function messageEl(m) {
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
        if (!box.querySelector('[data-id="' + m.id + '"]')) { box.appendChild(messageEl(m)); }
      });
    });
  }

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
