---
include("_db.pyp")
login_required()
title = "Upload"
error = None
MIME = {"mp4": "video/mp4", "webm": "video/webm", "ogv": "video/ogg", "mov": "video/quicktime", "mkv": "video/x-matroska"}
if method == "POST":
    rate_limit("upload:%d" % user["id"], 20, 3600)
    f = files.get("video")
    name = form.get("title", "").strip()[:200]
    ext = f.safe_name.rsplit(".", 1)[-1].lower() if f else ""
    if not f or not f.size:
        error = "Choose a video file"
    elif ext not in MIME:
        error = "Allowed: " + ", ".join(sorted(MIME))
    elif not name:
        error = "Give it a title"
    else:
        vid = db.insert("videos", user_id=user["id"], username=user["username"], title=name, ext=ext, mime=MIME[ext],
                        size=f.size, created=time.time())
        f.save(os.path.join(DATA, "%d.%s" % (vid, ext)))     # big uploads wait in a temp file; this is a move, not a copy
        redirect("/watch/%d" % vid)
---
<h1>Upload a video</h1>
{% if error %}<p class="error">{{ error }}</p>{% end %}
<form class="box" method="post" enctype="multipart/form-data">
  <input name="title" placeholder="Title" maxlength="200" required>
  <input name="video" type="file" accept="video/*" required>
  <button>Upload</button>
</form>
<p class="meta">Uploads up to <code>--max-upload</code> MB (default 1024) are streamed to disk, not held in memory.</p>
