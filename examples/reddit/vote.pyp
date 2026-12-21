---
include("_db.pyp")
login_required()
if method != "POST":
    abort(405)
kind, d = form.get("kind"), form.get("dir")
target = int(form["id"]) if form.get("id", "").isdigit() else 0
if kind not in ("post", "comment") or d not in ("up", "down") or not target:
    abort(400)
rate_limit("vote:%d" % user["id"], 60, 60)
new = 1 if d == "up" else -1
old = db.value("SELECT v FROM votes WHERE user_id = ? AND kind = ? AND target = ?", user["id"], kind, target)
with db.transaction():
    if old == new:                                    # the same arrow again takes the vote back
        db.run("DELETE FROM votes WHERE user_id = ? AND kind = ? AND target = ?", user["id"], kind, target)
    elif old is None:
        db.run("INSERT INTO votes (user_id, kind, target, v) VALUES (?, ?, ?, ?)", user["id"], kind, target, new)
    else:
        db.run("UPDATE votes SET v = ? WHERE user_id = ? AND kind = ? AND target = ?", new, user["id"], kind, target)
    table = "posts" if kind == "post" else "comments"
    db.run("UPDATE %s SET score = (SELECT COALESCE(SUM(v), 0) FROM votes WHERE kind = ? AND target = ?) WHERE id = ?" % table,
           kind, target, target)
if kind == "post":
    cache.delete("front:hot")
    cache.delete("front:new")
redirect(safe_next(form.get("next")))
---
