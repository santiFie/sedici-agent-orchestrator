"""
Frontend server-side: templates Jinja, estáticos y vistas HTML.

No es un proceso aparte: `apps/api` monta `apps.web.views.router` y sirve
`apps/web/static`. Las vistas usan los mismos flujos que la API JSON
(`apps.api.flows`), así ambas interfaces se comportan igual.
"""
