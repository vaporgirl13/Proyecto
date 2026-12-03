#!/usr/bin/env python3
"""
Sincroniza tu watchlist pública de Letterboxd con un watchlist.json estático y ligero.

Cada entrada del JSON tiene solo: letterboxd_slug, tmdb_id, imdb_id, title, year.
El launcher descarga pósteres y metadatos directamente de TMDB; el imdb_id sirve para los enlaces de Stremio.

Variables de entorno:
  LETTERBOXD_USER   (obligatoria)  tu usuario de Letterboxd
  TMDB_API_KEY      (obligatoria si hay películas nuevas)  clave v3 (32 caracteres) o token v4 "Read Access Token"
  TMDB_LANGUAGE     (opcional)     idioma de los títulos, por defecto es-ES
  WATCHLIST_FILE    (opcional)     ruta del JSON, por defecto watchlist.json
  ALLOW_EMPTY       (opcional)     "1" para permitir que una watchlist vacía borre todo el JSON

Reglas de caché:
  - Una película que ya está en el JSON con tmdb_id e imdb_id se reutiliza tal cual: no se consulta ni Letterboxd ni TMDB.
  - Si falta el imdb_id (TMDB aún no lo tenía), se reintenta solo contra TMDB en la siguiente ejecución.
  - Lo que ya no está en tu watchlist se elimina del JSON.
  - Si Letterboxd bloquea la lectura de la watchlist, el script falla SIN tocar el JSON (nunca se borra nada por un error).
"""
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://letterboxd.com"
TMDB_BASE = "https://api.themoviedb.org/3"
USER = os.environ.get("LETTERBOXD_USER", "").strip().strip("/")
TMDB_KEY = os.environ.get("TMDB_API_KEY", "").strip()
TMDB_LANGUAGE = os.environ.get("TMDB_LANGUAGE", "es-ES").strip() or "es-ES"
OUT = Path(os.environ.get("WATCHLIST_FILE", "watchlist.json"))
ALLOW_EMPTY = os.environ.get("ALLOW_EMPTY", "") == "1"

PAUSE = 1.0          # segundos entre peticiones a Letterboxd
MAX_PAGES = 300      # tope de seguridad (28 películas por página en Letterboxd)
MAX_BLOCKED = 3      # bloqueos seguidos al leer fichas de película antes de parar

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
}


class Blocked(Exception):
    """Letterboxd (Cloudflare) rechazó la petición."""


class NotFound(Exception):
    pass


class Unauthorized(Exception):
    """TMDB rechazó la clave."""


def warn(msg):
    print(f"::warning::{msg}", flush=True)


def error(msg):
    print(f"::error::{msg}", flush=True)


# ---------------------------------------------------------------------------------------------------- HTTP

def get(session, url, *, attempts=4, **kwargs):
    """GET con reintentos (red, 429, 5xx). 403 = bloqueo; 404 = no existe."""
    last = None
    for n in range(1, attempts + 1):
        try:
            r = session.get(url, timeout=30, **kwargs)
        except requests.RequestException as e:
            last = e
        else:
            if r.status_code == 200:
                return r
            if r.status_code == 404:
                raise NotFound(url)
            if r.status_code == 403:
                raise Blocked(url)
            if r.status_code == 401:
                raise Unauthorized(url.split("?")[0])
            last = RuntimeError(f"HTTP {r.status_code} en {url}")
            if r.status_code == 429:
                try:
                    time.sleep(min(float(r.headers.get("Retry-After", "")), 60))
                    continue
                except ValueError:
                    pass
            elif r.status_code < 500:
                break
        time.sleep(min(2 ** n, 30))
    raise last


def letterboxd_get(session, url):
    """Petición a Letterboxd con la pausa de cortesía (evita bloqueos desde las IPs de GitHub Actions)."""
    try:
        return get(session, url)
    finally:
        time.sleep(PAUSE)


# ---------------------------------------------------------------------------------------------------- Letterboxd

_TITLE_YEAR = re.compile(r"^(.*?)\s*\((\d{4})\)\s*$")


def parse_watchlist_page(html):
    """Devuelve [(slug, titulo_o_None, año_o_None)] en el orden de la página.

    Letterboxd ha cambiado el marcado varias veces, así que se prueban los atributos conocidos
    (data-film-slug, data-item-slug, data-target-link, data-item-link) y, como último recurso, los enlaces /film/<slug>/.
    """
    soup = BeautifulSoup(html, "html.parser")
    found = []

    def add(slug, name=None, year=None):
        if not slug:
            return
        if name and not year:
            m = _TITLE_YEAR.match(name)
            if m:
                name, year = m.group(1), m.group(2)
        found.append((slug.strip("/"), name or None, int(year) if year and str(year).isdigit() else None))

    selector = "[data-film-slug], [data-item-slug], [data-target-link^='/film/'], [data-item-link^='/film/']"
    for el in soup.select(selector):
        slug = el.get("data-film-slug") or el.get("data-item-slug")
        if not slug:
            link = el.get("data-target-link") or el.get("data-item-link") or ""
            m = re.match(r"^/film/([^/]+)/?", link)
            slug = m.group(1) if m else None
        name = el.get("data-film-name") or el.get("data-item-name")
        year = el.get("data-film-release-year") or el.get("data-item-release-year")
        add(slug, name, year)

    if not found:   # último recurso: enlaces a /film/<slug>/ dentro de la cuadrícula de pósteres
        for a in soup.select("ul.poster-list a[href^='/film/'], li.griditem a[href^='/film/'], li.poster-container a[href^='/film/']"):
            m = re.match(r"^/film/([^/]+)/?$", a.get("href", ""))
            if m:
                img = a.find("img")
                add(m.group(1), img.get("alt") if img else None)

    unique, seen = [], set()
    for item in found:
        if item[0] not in seen:
            seen.add(item[0])
            unique.append(item)
    return unique


def read_watchlist(session):
    """Recorre todas las páginas de la watchlist. Lanza excepción si no se puede leer completa."""
    films, seen = [], set()
    for page in range(1, MAX_PAGES + 1):
        url = f"{BASE}/{USER}/watchlist/page/{page}/"
        try:
            r = letterboxd_get(session, url)
        except NotFound:
            if page == 1:
                raise RuntimeError(f"No existe {url}: ¿el usuario es correcto y la watchlist es pública?")
            break
        new = [f for f in parse_watchlist_page(r.text) if f[0] not in seen]
        if not new:        # página vacía o repetida: fin de la lista
            if page == 1:
                print("La página 1 de la watchlist no tiene películas.", flush=True)
            break
        for f in new:
            seen.add(f[0])
        films.extend(new)
        print(f"  página {page}: {len(new)} películas", flush=True)
    else:
        raise RuntimeError(f"Se superó el tope de {MAX_PAGES} páginas")
    return films


def tmdb_id_from_film_page(html):
    """ID de TMDB de la ficha de Letterboxd: atributo data-tmdb-id del <body> o enlace a themoviedb.org."""
    soup = BeautifulSoup(html, "html.parser")
    body = soup.body
    if body is not None and body.get("data-tmdb-id", "").isdigit():
        kind = (body.get("data-tmdb-type") or "movie").lower()
        return int(body["data-tmdb-id"]), kind
    el = soup.select_one("[data-tmdb-id]")
    if el is not None and el.get("data-tmdb-id", "").isdigit():
        return int(el["data-tmdb-id"]), (el.get("data-tmdb-type") or "movie").lower()
    for a in soup.select("a[href*='themoviedb.org/']"):
        m = re.search(r"themoviedb\.org/(movie|tv)/(\d+)", a.get("href", ""))
        if m:
            return int(m.group(2)), m.group(1)
    return None, None


# ---------------------------------------------------------------------------------------------------- TMDB

def tmdb_movie(session, tmdb_id):
    """(imdb_id, title, year) de TMDB. imdb_id puede ser None si TMDB aún no lo tiene."""
    headers, params = {"Accept": "application/json"}, {"language": TMDB_LANGUAGE}
    if len(TMDB_KEY) > 40:                      # token v4 (JWT) en vez de la clave v3
        headers["Authorization"] = f"Bearer {TMDB_KEY}"
    else:
        params["api_key"] = TMDB_KEY
    r = get(session, f"{TMDB_BASE}/movie/{tmdb_id}", headers=headers, params=params)
    data = r.json()
    imdb = (data.get("imdb_id") or "").strip() or None
    date = data.get("release_date") or ""
    year = int(date[:4]) if date[:4].isdigit() else None
    title = (data.get("title") or data.get("original_title") or "").strip() or None
    return imdb, title, year


# ---------------------------------------------------------------------------------------------------- JSON

def load_cache():
    if not OUT.exists():
        return {}
    try:
        data = json.loads(OUT.read_text(encoding="utf-8"))
        return {e["letterboxd_slug"]: e for e in data if isinstance(e, dict) and e.get("letterboxd_slug")}
    except (ValueError, OSError) as e:
        warn(f"No se pudo leer {OUT} como caché ({e}); se empieza de cero.")
        return {}


def entry(slug, tmdb_id, imdb_id, title, year):
    return {"letterboxd_slug": slug, "tmdb_id": tmdb_id, "imdb_id": imdb_id, "title": title, "year": year}


def render(items):
    """Un objeto por línea: los cambios se ven bien en los diffs de git y el archivo sigue siendo ligero."""
    if not items:
        return "[]\n"
    return "[\n" + ",\n".join("  " + json.dumps(i, ensure_ascii=False, separators=(",", ":")) for i in items) + "\n]\n"


def is_complete(e):
    return bool(e.get("tmdb_id")) and bool(e.get("imdb_id"))


# ---------------------------------------------------------------------------------------------------- main

def main():
    if not USER:
        error("Falta la variable de entorno LETTERBOXD_USER.")
        return 2

    cache = load_cache()
    print(f"Caché: {len(cache)} películas en {OUT}", flush=True)

    lb = requests.Session()
    lb.headers.update(BROWSER_HEADERS)
    api = requests.Session()

    print(f"Leyendo la watchlist de {USER}…", flush=True)
    try:
        wanted = read_watchlist(lb)
    except Blocked as e:
        error(f"Letterboxd bloqueó la lectura de la watchlist ({e}). No se modifica {OUT}. "
              "Prueba a ejecutar sync.py desde tu casa o en un runner propio.")
        return 1
    except Exception as e:
        error(f"No se pudo leer la watchlist completa: {e}. No se modifica {OUT}.")
        return 1

    if not wanted and cache and not ALLOW_EMPTY:
        error("La watchlist salió vacía pero el JSON tenía películas: se descarta por seguridad "
              "(si de verdad la vaciaste, ejecuta con ALLOW_EMPTY=1).")
        return 1

    result, added, fixed, skipped, blocked_in_row = [], 0, 0, 0, 0
    stop_letterboxd = False

    for slug, lb_title, lb_year in wanted:
        old = cache.get(slug)
        if old and is_complete(old):                           # reutilizar sin consultar nada
            result.append(entry(slug, old["tmdb_id"], old["imdb_id"], old.get("title"), old.get("year")))
            continue

        tmdb_id = old.get("tmdb_id") if old else None
        if not tmdb_id:                                        # película nueva: ficha de Letterboxd
            if stop_letterboxd:
                skipped += 1
                continue
            try:
                r = letterboxd_get(lb, f"{BASE}/film/{slug}/")
                blocked_in_row = 0
            except Blocked:
                blocked_in_row += 1
                warn(f"Letterboxd bloqueó la ficha de {slug}; se reintentará en la próxima ejecución.")
                skipped += 1
                if blocked_in_row >= MAX_BLOCKED:
                    warn("Demasiados bloqueos seguidos: no se piden más fichas en esta ejecución.")
                    stop_letterboxd = True
                continue
            except Exception as e:
                warn(f"No se pudo leer la ficha de {slug}: {e}")
                skipped += 1
                continue
            tmdb_id, kind = tmdb_id_from_film_page(r.text)
            if not tmdb_id:
                warn(f"{slug}: la ficha no trae ID de TMDB.")
                skipped += 1
                continue
            if kind != "movie":
                warn(f"{slug}: Letterboxd lo enlaza como '{kind}' en TMDB, se omite.")
                skipped += 1
                continue

        if not TMDB_KEY:
            error("Falta TMDB_API_KEY y hay películas por resolver.")
            return 2
        try:
            imdb_id, title, year = tmdb_movie(api, tmdb_id)
        except Unauthorized:
            error("TMDB rechazó la clave (401): revisa el secreto TMDB_API_KEY. No se modifica el JSON.")
            return 1
        except NotFound:
            warn(f"{slug}: TMDB no conoce el id {tmdb_id}.")
            imdb_id, title, year = None, None, None
        except Exception as e:
            warn(f"{slug}: error consultando TMDB ({e}); se reintentará en la próxima ejecución.")
            skipped += 1
            continue

        title = title or (old or {}).get("title") or lb_title or slug
        year = year or (old or {}).get("year") or lb_year
        if lb_year and year and lb_year != year:
            print(f"  aviso: {slug}: Letterboxd dice {lb_year}, TMDB dice {year}", flush=True)
        if not imdb_id:
            warn(f"{slug}: TMDB aún no tiene imdb_id; se guarda sin él y se reintentará.")
        result.append(entry(slug, tmdb_id, imdb_id, title, year))
        if old:
            fixed += 1
        else:
            added += 1
        print(f"  + {title} ({year}) tmdb={tmdb_id} imdb={imdb_id}", flush=True)

    removed = len(set(cache) - {w[0] for w in wanted})
    print(f"Resumen: {len(result)} en el JSON · {added} nuevas · {fixed} completadas · "
          f"{removed} eliminadas · {skipped} pendientes", flush=True)

    text = render(result)
    if OUT.exists() and OUT.read_text(encoding="utf-8") == text:
        print("Sin cambios.", flush=True)
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"Escrito {OUT}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
