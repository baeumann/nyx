---
include("_db.pyp")
vid = db.one("SELECT id, ext, mime, title FROM videos WHERE id = ?", int(params["id"]) if params["id"].isdigit() else 0) or abort(404)
rng = request.headers.get("range", "")
if request.method == "GET" and (not rng or rng.startswith("bytes=0-")):      # count a view when playback starts
    db.run("UPDATE videos SET views = views + 1 WHERE id = ?", vid["id"])
# send_file answers Range requests, so the player can seek without downloading everything first
send_file(os.path.join(DATA, "%d.%s" % (vid["id"], vid["ext"])), vid["mime"])
---
