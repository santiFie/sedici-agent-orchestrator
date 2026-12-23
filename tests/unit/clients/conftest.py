"""Fixtures de los tests de clientes REST."""

from unittest.mock import AsyncMock, patch

import pytest

from packages.bulk_import.clients.deduplicator_client import DeduplicatorClient


@pytest.fixture(autouse=True)
def no_real_job_cancellation():
    """
    Los timeouts del deduplicador piden cancelar el job con un `PATCH`. En los tests unitarios no
    debe salir ningún request: con el backend de `make up` levantado cancelaría jobs reales.
    """
    with patch.object(DeduplicatorClient, "_cancel_job", new_callable=AsyncMock) as cancel:
        yield cancel
