---
include("_db.pyp")
pid = int(params["id"]) if params["id"].isdigit() else abort(404)
post = db.one("SELECT * FROM posts WHERE id = ? AND board = ?", pid, params["board"]) or abort(404)
title = post["title"]
error = None
if method == "POST":
    login_required()
    rate_limit("comment:%d" % user["id"], 30, 600)
    text = form.get("body", "").strip()
    parent = int(form["parent"]) if form.get("parent", "").isdigit() else None
    if parent and not db.value("SELECT id FROM comments WHERE id = ? AND post_id = ?", parent, pid):
        abort(400, "Unknown parent comment")
    if not text:
        error = "Write something first"
    else:
        with db.transaction():
            cid = db.insert("comments", post_id=pid, parent_id=parent, user_id=user["id"], username=user["username"],
                            body=text[:5000], created=time.time())
            db.run("UPDATE posts SET comments = comments + 1 WHERE id = ?", pid)
        publish("post:%d" % pid, {"id": cid, "parent": parent, "user": user["username"], "body": text[:5000]})   # live update
        redirect(request.path)
rows = db.query("SELECT * FROM comments WHERE post_id = ? ORDER BY score DESC, id LIMIT 500", pid)
kids = {}
for c in rows:
    kids.setdefault(c["parent_id"], []).append(c)
flat = []
def walk(parent_id, depth):
    for c in kids.get(parent_id, []):
        flat.append((depth, c))
        if depth < 8:
            walk(c["id"], depth + 1)
walk(None, 0)
mine = my_votes("comment", [c["id"] for c in rows])
post_vote = my_votes("post", [pid]).get(pid, 0)
---
<div class="post">
  {% include "_votes.pyp", kind="post", item=post, v=post_vote %}
  <div>
    <h2 style="margin:0">{{ post["title"] }}</h2>
    <div class="meta">r/<a href="/r/{{ post['board'] }}">{{ post["board"] }}</a> by <a href="/u/{{ post['username'] }}">{{ post["username"] }}</a>, {{ ago(post["created"]) }}</div>
    <div class="body">{{ post["body"] }}</div>
  </div>
</div>

{% if user %}
  {% if error %}<p class="error">{{ error }}</p>{% end %}
  <form class="card" method="post">
    <textarea name="body" rows="3" placeholder="What do you think?" required></textarea>
    <button>Comment</button>
  </form>
{% else %}
  <p><a href="/login?next={{ request.path }}">Log in</a> to comment.</p>
{% end %}

<div id="live"></div>
{% for depth, c in flat %}
  <div class="comment" style="margin-left: {{ depth * 1.2 }}em">
    <div style="display:flex;gap:.6em">
      {% include "_votes.pyp", kind="comment", item=c, v=mine.get(c["id"], 0) %}
      <div>
        <div class="meta"><a href="/u/{{ c['username'] }}">{{ c["username"] }}</a>, {{ ago(c["created"]) }}</div>
        <div class="body">{{ c["body"] }}</div>
        {% if user %}
          <details><summary class="meta">reply</summary>
            <form method="post"><input type="hidden" name="parent" value="{{ c['id'] }}">
              <textarea name="body" rows="2" required></textarea> <button>Reply</button></form>
          </details>
        {% end %}
      </div>
    </div>
  </div>
{% end %}

<script>
// New comments from other visitors show up at once (server-sent events; nothing is polled).
const live = document.getElementById("live");
new EventSource("/events/{{ post['id'] }}").onmessage = function (e) {
  const c = JSON.parse(e.data);
  const box = document.createElement("div");
  box.className = "comment";
  box.innerHTML = "<div class='meta'></div><div class='body'></div>";
  box.children[0].textContent = c.user + ", just now";
  box.children[1].textContent = c.body;
  live.prepend(box);
};
</script>
