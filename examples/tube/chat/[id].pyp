---
include("_db.pyp")
room = "chat:" + params["id"]
if not db.value("SELECT id FROM videos WHERE id = ?", int(params["id"]) if params["id"].isdigit() else 0):
    abort(404)

def on_open(ws):
    ws.subscribe(room)                                  # everything published to the room arrives here
    ws.send({"user": "", "text": "welcome, you can read along" if not ws.user else "welcome, " + ws.user["username"]})

def on_message(ws, text):
    if not ws.user or not isinstance(text, str):         # only logged-in users may write
        return
    site.rate_limit("chat:%d" % ws.user["id"], 20, 60)    # shared by all workers; raises when exceeded (the message is dropped)
    publish(room, {"user": ws.user["username"], "text": text.strip()[:300]})

websocket(on_open=on_open, on_message=on_message)
---
