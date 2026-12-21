---
include("_db.pyp")
vid = db.one("SELECT * FROM videos WHERE id = ?", int(params["id"]) if params["id"].isdigit() else 0) or abort(404)
title = vid["title"]
---
<h1>{{ vid["title"] }}</h1>
<video controls preload="metadata" src="/v/{{ vid['id'] }}"></video>
<p class="meta">by {{ vid["username"] }}, {{ vid["views"] }} views, {{ human(vid["size"]) }}</p>

<h3>Live chat</h3>
<div id="chat"></div>
{% if user %}
<form id="f" class="box" style="grid-template-columns:1fr auto"><input id="t" autocomplete="off" maxlength="300" placeholder="Say something"><button>Send</button></form>
{% else %}<p><a href="/login">Log in</a> to chat.</p>{% end %}
<script>
// A WebSocket per viewer.  The server keeps no thread per connection, so thousands of viewers are fine.
const chat = document.getElementById("chat");
const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/chat/{{ vid['id'] }}");
ws.onmessage = function (e) {
  const m = JSON.parse(e.data);
  const line = document.createElement("div");
  line.textContent = (m.user ? m.user + ": " : "") + m.text;
  chat.appendChild(line);
  chat.scrollTop = chat.scrollHeight;
};
const form = document.getElementById("f");
if (form) form.onsubmit = function (ev) {
  ev.preventDefault();
  const t = document.getElementById("t");
  if (t.value.trim()) ws.send(t.value);
  t.value = "";
};
</script>
