"""Показать личные ссылки для входа: docker compose exec couple_site python links.py"""
import app

conn = app.connect()
for line in app.entry_links(conn):
    print(line)
conn.close()
