<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ title or "nyx" }}</title>
  <link rel="stylesheet" href="/css/site.css">
</head>
<body>
<nav>
  <a href="/">Home</a>
  <a href="/guestbook">Guestbook</a>
  <a href="/counter">Counter</a>
  <a href="/users/42">Route params</a>
  <a href="/api/time">JSON</a>
</nav>
<main>
{{ content }}
</main>
</body>
</html>
