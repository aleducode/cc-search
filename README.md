# cc·search

Buscador local profesional para tus sesiones de **Claude Code** (`~/.claude/projects/`).

**Cero dependencias** — solo Python 3 estándar (SQLite FTS5 incluido). Nada sale de tu máquina.

![](https://img.shields.io/badge/python-3.9+-blue) ![](https://img.shields.io/badge/deps-0-brightgreen)

## Instalación

Con [uv](https://docs.astral.sh/uv/) (recomendado, un solo comando, no instala nada permanente):

```bash
uvx --from git+https://github.com/aleducode/cc-search cc-search
```

Con [pipx](https://pipx.pypa.io/):

```bash
pipx install git+https://github.com/aleducode/cc-search
cc-search
```

O clonando:

```bash
git clone https://github.com/aleducode/cc-search && cd cc-search
./run.sh
```

Cualquiera de las tres abre http://localhost:7777 en tu navegador, indexando primero tus sesiones (incremental: la primera vez tarda unos segundos, después solo procesa lo que cambió).

```
cc-search --port 8080     # otro puerto
cc-search --no-open       # sin abrir el navegador
cc-search --reindex       # solo reindexar y salir
```

El índice vive en `~/.cc-search/index.db`.

## Qué indexa

De cada mensaje de cada sesión:

| Rol | Contenido |
|---|---|
| `user` | Lo que escribiste |
| `assistant` | Respuestas de Claude |
| `thinking` | Razonamiento interno del modelo |
| `tool_use` | Herramientas invocadas y sus argumentos |
| `tool_result` | Salida de las herramientas (truncada a 4KB) |

Incluye las conversaciones de **subagentes** (`<sesión>/subagents/*.jsonl`), marcadas con `⑂` y atribuidas a su sesión padre.

## Búsqueda

- **Full-text FTS5** con ranking BM25 e insensible a acentos (`busqueda` encuentra `búsqueda`)
- **Prefijos automáticos**: `index` encuentra `indexer`, `indexing`…
- **Frases exactas** con comillas: `"connection refused"`
- **Filtros**: proyecto (sidebar), rol (chips), rango de fechas, orden por relevancia o recencia
- **Clic en un resultado** abre la conversación completa con el mensaje centrado y resaltado
- Atajo `/` para enfocar el buscador, `Esc` para cerrar

## Arquitectura

```
cc_search/indexer.py     parser JSONL → SQLite (~/.cc-search/index.db) con FTS5
cc_search/server.py      HTTP server (stdlib) + API JSON: /api/search, /api/sessions,
                         /api/session/<id>, /api/projects, /api/stats, /api/reindex
cc_search/static/        UI single-page
```

## Privacidad

Todo es 100% local: el servidor solo escucha en `127.0.0.1` y no hace ninguna petición externa. Tus transcripciones nunca salen de tu máquina.

## Licencia

MIT
