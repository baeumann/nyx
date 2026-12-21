<form class="votes" method="post" action="/vote">
  <input type="hidden" name="kind" value="{{ kind }}"><input type="hidden" name="id" value="{{ item['id'] }}">
  <input type="hidden" name="next" value="{{ request.target }}">
  <button name="dir" value="up" class="{{ 'on' if v == 1 else '' }}" title="upvote">▲</button>
  <b>{{ item["score"] }}</b>
  <button name="dir" value="down" class="{{ 'on' if v == -1 else '' }}" title="downvote">▼</button>
</form>
