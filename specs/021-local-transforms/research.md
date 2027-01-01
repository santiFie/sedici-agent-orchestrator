# Research: Transformaciones locales

Sale de leer y ejecutar el código del repo. No se consultó un DSpace real ni el backend de crosswalk.

## R1. Reescribir o mover el generador

- **Decision**: reescribirlo en un módulo, con un paquete de referencia que fija la salida.
- **Rationale**: cuatro de los seis defectos están en el script, y son unas 380 líneas para una función que
  cabe en una fracción. Moverlo tal cual llevaría al paquete nuevo el manejo de bytes y el `sys.path`.
- **Alternatives considered**: moverlo y corregirlo encima. El diff sería más fácil de comparar, pero habría
  que tocar casi todas sus funciones.

## R2. `csv` o pandas para leer

- **Decision**: el módulo `csv`.
- **Rationale**: no infiere tipos, así que los defectos 1 y 2 no pueden volver. El script actual ya lo usa
  después del CSV temporal. Además, evita una dependencia pesada en el paquete.
- **Alternatives considered**: pandas con `dtype=str, keep_default_na=False`. Funciona, pero depende de
  recordar las dos opciones y renombra las columnas repetidas.

## R3. Armar el XML

- **Decision**: seguir armando el texto, con el escape de la biblioteca estándar.
- **Rationale**: el formato actual tiene espacios propios (`element="title"  language="es" `). Para ser
  idéntico byte a byte hay que escribirlo igual.
- **Alternatives considered**: `ElementTree`. Es equivalente para DSpace, pero cambia todos los bytes y deja
  sin sentido la comparación con la referencia.

## R4. Caracteres que XML no admite

- **Decision**: quitarlos y avisar.
- **Rationale**: son invisibles y suelen venir de copiar un PDF. Detener un lote entero por uno es
  desproporcionado.
- **Alternatives considered**: fallar; reemplazarlos por un espacio, que partiría palabras.

## R5. Restos de una generación anterior

- **Decision**: armar en un temporal y reemplazar el destino, con control de su contenido.
- **Rationale**: cubre también la caída a mitad de la escritura. El control evita borrar una carpeta ajena si
  `saf_output_path` se configuró mal.
- **Alternatives considered**: borrar solo los `item_NNN` sobrantes al final. Una caída dejaría mezclados ítems
  nuevos y viejos.

## R6. Adjuntos con el mismo nombre

- **Decision**: agregar un sufijo.
- **Rationale**: la spec pide incluir todos. El sufijo conserva el nombre actual en el caso común.
- **Alternatives considered**: conservar los acentos o las subcarpetas. Cambia los nombres de los lotes que hoy
  salen bien.

## R7. Dónde se traduce el error

- **Decision**: en un clasificador del perfil del nodo.
- **Rationale**: es la convención de la F3, y el test que exige un code por excepción ya lee esas tablas.
- **Alternatives considered**: capturar en el nodo y devolver `report(...)`, como hoy. Menos cambios, pero deja
  dos formas de traducir excepciones de los paquetes.

## R8. Alcance de `MetadataCorrections`

- **Decision**: mover los correctores a `packages/transforms`, sin cambios, y después corregir la lectura del
  nodo y quitar el reemplazo de `"nan"`.
- **Rationale**: se verificó que ese nodo ya entrega `2024.0` y el ISSN sin ceros. Corregir solo el SAF no
  cambiaría el resultado. Las etapas anteriores leen los números como texto. Los correctores son
  locales y solo dependen de pandas; las reglas de SCOPUS y la UNLP son de datos, no de orquestación.
- **Alternatives considered**: dejarlos en `scripts/`, como decía la primera versión del plan. Obligaría a tocar
  el mismo código dos veces.
