<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ title or "nyxit" }}</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body>
<header>
  <a class="logo" href="/">nyxit</a>
  <a href="/?sort=new">new</a>
  <span class="grow"></span>
  {% if user %}
    <a href="/u/{{ user['username'] }}">{{ user["username"] }}</a>
    <form method="post" action="/logout"><button class="link">log out</button></form>
  {% else %}
    <a href="/login">log in</a> <a href="/register">sign up</a>
  {% end %}
</header>
<main>
{{ content }}
</main>
</body>
</html>
