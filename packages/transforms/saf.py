"""
Generación del paquete SAF (*Simple Archive Format*), el formato que importa DSpace.

`write_saf` lee el CSV listo para SEDICI y escribe una carpeta por ítem:

    saf_output/
    └── item_001/
        ├── dublin_core.xml         metadatos del esquema `dc`
        ├── metadata_<esquema>.xml  uno por cada esquema del encabezado
        ├── contents                un nombre de adjunto por línea
        └── <adjuntos>

Todo el CSV se lee como texto: un valor llega al paquete como está escrito. El formato de los archivos
es el de `dspace-csv-archive` ("DSpace CSV Archive"), la herramienta que usaba antes el pipeline y en
la que se basa este módulo.
"""

from __future__ import annotations

import logging
import re
import shutil
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from packages.transforms.csv_text import read_csv_text
from packages.transforms.errors import CsvReadError, SafGenerationError

logger = logging.getLogger(__name__)

_FILES_COLUMN = "files"
_SEPARATOR = "||"
_CONTENTS = "contents"
_DUBLIN_CORE = "dublin_core.xml"

# Solo los espacios ASCII: un espacio duro al borde de un valor se conserva
_BLANKS = " \t\n\r\x0b\x0c"
# Lo que no admite XML 1.0 (https://www.w3.org/TR/xml/#charsets)
_INVALID_XML = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_ITEM_DIR = re.compile(r"item_\d{3,}")
# DSpace lee como metadatos todos los archivos con este nombre
_METADATA_FILE = re.compile(r"metadata_.*\.xml")


@dataclass(frozen=True)
class _Field:
    """Columna de metadatos: `esquema.elemento[.calificador]`, con idioma opcional."""

    index: int
    column: str
    schema: str
    open_tag: str


@dataclass(frozen=True)
class _Table:
    """CSV ya leído: qué columna es cada cosa y las filas, completadas al ancho del encabezado."""

    fields: list[_Field]
    files_columns: list[int]
    rows: list[list[str]]

    @property
    def schemas(self) -> list[str]:
        """Esquemas del encabezado, en orden de aparición."""
        return list(dict.fromkeys(field.schema for field in self.fields))


def write_saf(csv_path: str, output_dir: str) -> int:
    """
    Genera en `output_dir` el paquete SAF del CSV y devuelve la cantidad de ítems.

    El paquete se arma en `<output_dir>.tmp` y reemplaza al destino recién cuando está completo: si
    algo falla, el destino queda como estaba. Los adjuntos (columna `files`) se buscan en la carpeta
    que contiene a `output_dir` y no pueden estar afuera de ella.

    Args:
        csv_path: CSV en formato SEDICI, en UTF-8.
        output_dir: carpeta del paquete. Si existe, solo puede tener ítems de un SAF anterior.

    Raises:
        SafGenerationError: el CSV no se puede leer o no tiene filas, falta un adjunto o está fuera
            de la carpeta, el destino tiene otro contenido o falló el disco.
    """
    table = _read_table(csv_path)
    output = Path(output_dir).absolute()
    staging = output.with_name(f"{output.name}.tmp")
    previous = output.with_name(f"{output.name}.old")
    try:
        for folder in (output, staging, previous):
            _check_replaceable(folder)
        output.parent.mkdir(parents=True, exist_ok=True)
        # Restos de una generación interrumpida
        for folder in (staging, previous):
            if folder.exists():
                shutil.rmtree(folder)
        try:
            staging.mkdir()
            for number, row in enumerate(table.rows, start=1):
                _write_item(staging / f"item_{number:03d}", table, row, output.parent)
            _replace(output, staging, previous)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    except OSError as exc:
        raise SafGenerationError(f"No se pudo escribir el SAF en '{output}': {exc}") from exc
    logger.info("[SAF] %d ítems generados en '%s'", len(table.rows), output)
    return len(table.rows)


def _replace(output: Path, staging: Path, previous: Path) -> None:
    """Pone `staging` en lugar de `output`. El paquete anterior se aparta y se borra recién al final."""
    if not output.exists():
        staging.rename(output)
        return
    output.rename(previous)
    try:
        staging.rename(output)
    except BaseException:
        previous.rename(output)
        raise
    try:
        shutil.rmtree(previous)
    except OSError as exc:
        # El paquete nuevo ya está completo en su lugar
        logger.warning("[SAF] No se pudo borrar el paquete anterior '%s': %s", previous, exc)


def _check_replaceable(folder: Path) -> None:
    """Exige que `folder` no exista o que solo tenga ítems de un SAF: la ruta puede ser de otra cosa."""
    if not folder.exists() and not folder.is_symlink():
        return
    if folder.is_symlink() or not folder.is_dir():
        raise SafGenerationError(f"El destino del SAF '{folder}' no es una carpeta.")
    for child in folder.iterdir():
        if child.is_symlink() or not child.is_dir() or not _ITEM_DIR.fullmatch(child.name):
            raise SafGenerationError(
                f"El destino del SAF '{folder}' tiene contenido que no es de un SAF ('{child.name}'): no se borra."
            )


# ---------------------------------------------------------------------------
# Lectura del CSV
# ---------------------------------------------------------------------------

def _read_table(path: str) -> _Table:
    """Lee el CSV y reconoce sus columnas."""
    try:
        header, rows = read_csv_text(path)
    except CsvReadError as exc:
        raise SafGenerationError(str(exc)) from exc
    if not rows:
        raise SafGenerationError(f"El CSV '{path}' no tiene registros.")
    return _Table(*_parse_header(header), rows)


def _parse_header(header: list[str]) -> tuple[list[_Field], list[int]]:
    """Separa las columnas de metadatos de la de adjuntos y descarta las que no son ninguna de las dos."""
    fields: list[_Field] = []
    files_columns: list[int] = []
    omitted: list[str] = []
    for index, raw in enumerate(header):
        column, removed = _INVALID_XML.subn("", raw)
        column = column.strip()
        if removed:
            logger.warning("[SAF] Encabezado '%s': se quitaron %d caracteres que XML no admite", column, removed)
        # Columnas de índice que agrega pandas
        if not column or column.startswith("Unnamed:"):
            continue
        if column == _FILES_COLUMN:
            files_columns.append(index)
        elif (field := _parse_field(index, column)) is not None:
            fields.append(field)
        else:
            omitted.append(column)
    if omitted:
        logger.warning("[SAF] Columnas sin elemento de metadato, omitidas del paquete: %s", ", ".join(omitted))
    return fields, files_columns


def _parse_field(index: int, column: str) -> _Field | None:
    """Metadato de una columna (`dc.title[es]`, `dc.title es`), o None si no identifica ninguno."""
    name, *rest = re.split(r"[ \[]", column, maxsplit=1)
    schema, *parts = name.split(".")
    if not schema or not parts or not parts[0]:
        return None
    language = re.search(r"[A-Za-z0-9_-]+", rest[0]) if rest else None
    # Los dos espacios entre atributos son del formato original
    tag = f' element="{_escape_attribute(parts[0])}" '
    if len(parts) > 1:
        tag += f' qualifier="{_escape_attribute(parts[1])}" '
    if language:
        tag += f' language="{language.group()}" '
    return _Field(index, column, schema, f"<dcvalue{tag}>")


# ---------------------------------------------------------------------------
# Escritura de un ítem
# ---------------------------------------------------------------------------

def _write_item(folder: Path, table: _Table, row: list[str], base_dir: Path) -> None:
    """Escribe la carpeta de un ítem. Los errores de disco nombran el ítem."""
    try:
        folder.mkdir()
        references = [ref for index in table.files_columns for ref in _split(row[index])]
        names = _copy_attachments(folder, references, base_dir)
        _write_text(folder / _CONTENTS, "".join(f"{name}\n" for name in names))

        lines: dict[str, list[str]] = {schema: [] for schema in table.schemas}
        for field in table.fields:
            for value in _split(_clean(row[field.index], folder.name, field.column)):
                lines[field.schema].append(f"{field.open_tag}{_escape(value)}</dcvalue>\n")
        for schema, values in lines.items():
            _write_metadata(folder, schema, values)
    except OSError as exc:
        raise SafGenerationError(f"{folder.name}: no se pudo escribir el ítem: {exc}") from exc


def _write_metadata(folder: Path, schema: str, values: list[str]) -> None:
    """Escribe el XML de un esquema, aunque el ítem no tenga valores en él."""
    if schema == "dc":
        name, root = _DUBLIN_CORE, "<dublin_core>"
    else:
        name, root = f"metadata_{schema}.xml", f'<dublin_core schema="{_escape_attribute(schema)}">'
    _write_text(folder / name, f"{root}\n{''.join(values)}</dublin_core>\n")


def _write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def _split(cell: str) -> list[str]:
    """Valores de una celda, sin espacios en los bordes y sin los vacíos."""
    return [value for part in cell.split(_SEPARATOR) if (value := part.strip(_BLANKS))]


def _clean(cell: str, item: str, column: str) -> str:
    """Quita los caracteres que XML no admite y avisa: suelen venir de copiar texto de un PDF."""
    cleaned, removed = _INVALID_XML.subn("", cell)
    if removed:
        logger.warning("[SAF] %s: se quitaron %d caracteres que XML no admite de '%s'", item, removed, column)
    return cleaned


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _escape_attribute(text: str) -> str:
    return _escape(text).replace('"', "&quot;")


# ---------------------------------------------------------------------------
# Adjuntos
# ---------------------------------------------------------------------------

def _copy_attachments(folder: Path, references: list[str], base_dir: Path) -> list[str]:
    """Copia los adjuntos al ítem y devuelve sus nombres finales. Un archivo repetido se copia una vez."""
    sources: dict[Path, str] = {}
    for reference in references:
        sources.setdefault(_resolve_attachment(folder.name, reference, base_dir), Path(reference).name)
    names: list[str] = []
    for source, original_name in sources.items():
        name = _unique_name(original_name, names)
        shutil.copy(source, folder / name)
        names.append(name)
    return names


def _resolve_attachment(item: str, reference: str, base_dir: Path) -> Path:
    """
    Ruta real de un adjunto, con los enlaces simbólicos resueltos.

    Raises:
        SafGenerationError: el adjunto no existe, no es un archivo o está fuera de `base_dir`.
    """
    path = base_dir / reference
    if "\0" in reference or not path.is_file():
        raise SafGenerationError(f"{item}: no existe el adjunto '{reference}' en '{base_dir}'.")
    resolved = path.resolve()
    if not resolved.is_relative_to(base_dir.resolve()):
        raise SafGenerationError(f"{item}: el adjunto '{reference}' está fuera de la carpeta '{base_dir}'.")
    return resolved


def _unique_name(original: str, used: list[str]) -> str:
    """
    Nombre del adjunto en el ítem: ASCII, sin acentos, distinto de los demás y de los archivos del paquete.
    """
    ascii_name = unicodedata.normalize("NFD", original).encode("ascii", "ignore").decode()
    # Un salto de línea partiría el nombre en `contents`
    name = "".join(char for char in ascii_name if char.isprintable()).strip() or "adjunto"
    if _METADATA_FILE.fullmatch(name):
        # Un sufijo no alcanza: `metadata_dc_2.xml` también se lee como metadatos
        name = f"adjunto_{name}"
    taken = {*used, _CONTENTS, _DUBLIN_CORE}
    candidate, number = name, 2
    while candidate in taken:
        candidate = f"{Path(name).stem}_{number}{Path(name).suffix}"
        number += 1
    return candidate
