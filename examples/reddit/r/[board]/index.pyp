---
include("_db.pyp")
board = params["board"]
if not re.fullmatch(r"[a-z0-9_]{2,40}", board):
    abort(404, "Board names are 2-40 letters, digits or _")
title = "r/" + board
error = None
if method == "POST":
    login_required()
    rate_limit("post:%d" % user["id"], 10, 600)
    t, b = form.get("title", "").strip(), form.get("body", "").strip()
    if not t:
        error = "A title is required"
    else:
        pid = db.insert("posts", board=board, user_id=user["id"], username=user["username"], title=t[:300], body=b[:20000],
                        created=time.time())
        cache.delete("front:hot")
        cache.delete("front:new")
        redirect("/r/%s/%d" % (board, pid))
posts = db.query("SELECT id, board, username, title, score, comments, created FROM posts WHERE board = ? ORDER BY id DESC LIMIT 50", board)
mine = my_votes("post", [p["id"] for p in posts])
---
<h1>r/{{ board }}</h1>
{% if user %}
  {% if error %}<p class="error">{{ error }}</p>{% end %}
  <form class="card" method="post">
    <input name="title" placeholder="Title" maxlength="300" required>
    <textarea name="body" rows="4" placeholder="Text (optional)"></textarea>
    <button>Post to r/{{ board }}</button>
  </form>
{% else %}
  <p><a href="/login?next=/r/{{ board }}">Log in</a> to post.</p>
{% end %}
{% for p in posts %}
  <div class="post">
    {% include "_votes.pyp", kind="post", item=p, v=mine.get(p["id"], 0) %}
    <div>
      <a href="/r/{{ p['board'] }}/{{ p['id'] }}"><b>{{ p["title"] }}</b></a>
      <div class="meta">by <a href="/u/{{ p['username'] }}">{{ p["username"] }}</a>, {{ ago(p["created"]) }}, {{ p["comments"] }} comments</div>
    </div>
  </div>
{% end %}
