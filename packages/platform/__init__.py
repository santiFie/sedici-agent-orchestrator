"""
Plataforma compartida por `apps/api` y `apps/worker`.

Contiene la base de datos (modelos y migraciones), la autenticación, el RBAC,
el runtime de runs/eventos, la auditoría y la cola de Procrastinate. No
depende de FastAPI salvo en `auth/dependencies.py`.
"""
