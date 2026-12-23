"""
Lógica determinista de los separadores de campos multivalor (Fase 2, sin LLM).

Responde tres preguntas sobre una columna de autores o de temas:
  - **¿Qué filas conviene mirar?** `multi_value_score` puntúa cuán probable es que una celda tenga
    más de un valor, y `rank_samples` elige hasta 5 filas distintas con los puntajes más altos.
    Se puntúa la columna entera: las primeras filas pueden tener un solo autor.
  - **¿Qué separadores son candidatos?** `candidate_literals`: los conocidos más los símbolos que
    aparecen en los datos, salvo la puntuación que forma parte de los nombres.
  - **¿El separador elegido es correcto?** `evaluate_separator` aplica tres señales: quedaron
    valores sin separar, se partieron valores que iban juntos, o se perdió texto.

Todo se evalúa con `apply_separator`, que hace lo mismo que el motor de crosswalk
(`re.sub(patrón, "|", valor)`), no `re.split`: con grupos de captura dan resultados distintos.
La heurística siempre usa el valor completo; solo se truncan los textos que ve el LLM o el operador.
"""

from __future__ import annotations

import html
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal, Sequence

SeparatorKind = Literal["literal", "regex"]

# Separador del formato genérico: con él une los valores el motor de crosswalk
JOINER = "|"
# Separador literal de un config cuya columna no es multivalor: no aparece en los datos
NO_SEPARATOR = "||"

# Literales conocidos, los más específicos primero. El punto no está: separa iniciales ("J. Pérez"),
# así que solo se usa dentro de un regex que mire el contexto
LITERAL_CANDIDATES: tuple[str, ...] = ("||", "|", ";;", ";", ",,", ",")

# Puntuación que forma parte de los nombres y los términos ("O'Brien", "Pérez-Gil", "ISO 8601:2004"):
# nunca se propone como separador
LEXICAL_PUNCTUATION: frozenset[str] = frozenset("-'’`:/()[].\"“”«»‐‑–—´")

# Símbolos no ASCII que sí se usan como separador. El resto ("Ã©", "§") suele ser texto mal codificado
_EXTRA_SYMBOLS: frozenset[str] = frozenset("•¦")

MAX_SAMPLE_ROWS = 5
MAX_EVALUATED_ROWS = 200
_MAX_VISIBLE_CHARS = 350
_MAX_VISIBLE_TOKENS = 12

# Puntajes de `multi_value_score`: desde `STRONG_SCORE` la celda tiene evidencia clara de varios valores
STRONG_SCORE = 2

# Proporción máxima de filas con cada problema para aceptar un separador
_MAX_FAILED_RATIO = 0.2
# Un valor más largo que esto probablemente sean varios sin separar
_MAX_TOKEN_CHARS = {"author": 60, "subject": 100}
_MAX_AUTHOR_WORDS = 8

_SYMBOL_RUN = re.compile(r"([^\w\s])\1*")
# "AadE." o "GómezJuan": una minúscula pegada a una mayúscula. Con una sola minúscula es "McDonald"
_GLUED_NAMES = re.compile(r"[a-zà-öø-ÿ]{2}[A-ZÀ-ÖØ-Þ]")
_CONNECTOR = re.compile(r"\s(?:and|y|e|et|und)\s", re.IGNORECASE)
# "Pérez Juan / Gómez Ana": la barra forma parte de muchos términos, pero con espacios puede separar autores
_SPACED_SLASH = re.compile(r"\s/\s")
# "Doe J. Smith": apellido, inicial y otro apellido
_INITIAL_THEN_NAME = re.compile(r"[a-zà-öø-ÿ]{2}\s+(?:[A-ZÀ-ÖØ-Þ]\.\s*)+[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]")
# "Perez J. Gomez M.": el par apellido e iniciales, dos veces seguidas
_REPEATED_NAME_INITIALS = re.compile(r"(?:\b[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]+\s+(?:[A-ZÀ-ÖØ-Þ]\.\s*)+){2}")
# Solo iniciales: "J.", "M. A.", "JP"
# Un apellido en mayúsculas ("LEE", "DIAZ M") no cuenta: las iniciales van de a una o dos letras
_ONLY_INITIALS = re.compile(r"^(?:[A-ZÀ-ÖØ-Þ]{1,2}[.\-\s]+){0,3}[A-ZÀ-ÖØ-Þ]{1,2}\.?$")
# Palabras que un separador puede consumir sin perder información
_CONSUMABLE_WORDS: frozenset[str] = frozenset({"", "and", "y", "e", "et", "und"})


# ---------------------------------------------------------------------------
# Motor
# ---------------------------------------------------------------------------

def apply_separator(value: str, kind: SeparatorKind, separator: str) -> list[str]:
    """
    Valores en que queda dividida una celda, con la semántica del motor de crosswalk.

    Raises:
        re.error: si `kind` es "regex" y el patrón no compila.
    """
    replaced = re.sub(separator, JOINER, value) if kind == "regex" else value.replace(separator, JOINER)
    return [token.strip() for token in html.unescape(replaced).split(JOINER) if token.strip()]


def occurs(value: str, kind: SeparatorKind, separator: str) -> bool:
    """
    True si el separador aparece en la celda.

    Hace falta además de `apply_separator`: una celda con "|" queda dividida con cualquier separador,
    porque "|" es el de salida. Un literal que también existe duplicado no aparece dentro del doble:
    en "A || B" el separador es "||", no "|".
    """
    if kind == "regex":
        return re.search(separator, value) is not None
    if separator * 2 in LITERAL_CANDIDATES:
        symbol = re.escape(separator)
        return re.search(f"(?<!{symbol}){symbol}(?!{symbol})", value) is not None
    return separator in value


def splits(value: str, kind: SeparatorKind, separator: str) -> bool:
    """True si el separador aparece en la celda y la divide en más de un valor."""
    return occurs(value, kind, separator) and len(apply_separator(value, kind, separator)) > 1


def _lost_text(value: str, kind: SeparatorKind, separator: str) -> str:
    """Letras o números que el separador borra (el motor reemplaza todo lo que matchea, grupos incluidos)."""
    if kind != "regex":
        return ""
    for match in re.finditer(separator, value):
        words = re.sub(r"[\W_]+", " ", match.group(0)).strip()
        if words.lower() not in _CONSUMABLE_WORDS:
            return match.group(0)
    return ""


# ---------------------------------------------------------------------------
# Selección de muestras
# ---------------------------------------------------------------------------

def data_symbols(value: str) -> list[str]:
    """Símbolos (o repeticiones de un símbolo, como "%%") que podrían separar valores en `value`."""
    return [
        match.group(0) for match in _SYMBOL_RUN.finditer(value)
        if (match.group(1).isascii() or match.group(1) in _EXTRA_SYMBOLS)
        and match.group(1) not in LEXICAL_PUNCTUATION and match.group(1) not in ",;|"
    ]


def multi_value_score(value: str) -> int:
    """
    Cuán probable es que la celda tenga más de un valor (0 = parece tener uno solo).

    Con `STRONG_SCORE` o más la evidencia es clara. Un puntaje menor es una duda: por ejemplo,
    "Pérez García, Juan Carlos" puede ser un autor o dos.
    """
    text = html.unescape(value).strip()
    score = 0
    if any(len(apply_separator(text, "literal", sep)) > 1 for sep in (";", "|", "\n", *set(data_symbols(text)))):
        score += 3
    commas = [part.strip() for part in text.split(",") if part.strip()]
    if len(commas) > 2:
        score += 2
    elif len(commas) == 2 and all(len(part.split()) > 1 for part in commas):
        score += 1
    if _GLUED_NAMES.search(text):
        score += 2
    if _CONNECTOR.search(text):
        score += 1
    if _SPACED_SLASH.search(text):
        score += 1
    if _INITIAL_THEN_NAME.search(text):
        score += 1
    # La señal anterior sola es una duda: "Doe J. Smith" puede ser una persona con inicial intermedia.
    # Si el par apellido e iniciales se repite, ya son dos autores: este punto, sumado al anterior, llega a
    # `STRONG_SCORE`. Sin él, en "Perez J. Gomez M." no se evalúa ningún separador y el agente de regex
    # nunca recibe un "CORRECTO"
    if _REPEATED_NAME_INITIALS.search(text):
        score += 1
    if len(text) > 40:
        score += 1
    return score


def _distinct(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(value.strip() for value in values if value and value.strip()))


def strong_values(values: Iterable[str]) -> list[str]:
    """Valores distintos con evidencia clara de tener más de un autor o tema."""
    return [value for value in _distinct(values) if multi_value_score(value) >= STRONG_SCORE]


def has_doubt(values: Iterable[str]) -> bool:
    """True si alguna celda podría tener más de un valor, aunque no haya evidencia clara."""
    return any(multi_value_score(value) > 0 for value in _distinct(values))


def rank_samples(values: Iterable[str], n: int = MAX_SAMPLE_ROWS) -> list[str]:
    """
    Las `n` celdas distintas que mejor muestran cómo se separan los valores.

    Primero las de mayor puntaje; a igual puntaje, las de largo intermedio (las muy cortas muestran
    poco y las muy largas no entran completas en pantalla).
    """
    return sorted(_distinct(values), key=lambda value: (-multi_value_score(value), abs(len(value) - 120)))[:n]


# ---------------------------------------------------------------------------
# Candidatos
# ---------------------------------------------------------------------------

def candidate_literals(values: Iterable[str]) -> list[str]:
    """
    Separadores literales que dividen al menos uno de los valores: los conocidos y los símbolos
    que aparecen en los datos, del más frecuente al menos frecuente.
    """
    distinct = _distinct(values)
    symbols = Counter(symbol for value in distinct for symbol in set(data_symbols(html.unescape(value))))
    if any("\n" in value for value in distinct):
        symbols["\n"] += 1
    candidates = [*LITERAL_CANDIDATES, *(symbol for symbol, _ in symbols.most_common())]
    return [sep for sep in candidates if any(splits(value, "literal", sep) for value in distinct)]


# ---------------------------------------------------------------------------
# Evaluación de un separador
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SeparatorIssue:
    """Una fila que el separador no divide bien."""

    signal: Literal["under_segmentation", "over_segmentation", "text_loss"]
    original: str
    tokens: list[str]
    detail: str


@dataclass
class SeparatorEvaluation:
    """Resultado de aplicar un separador a las filas con evidencia de varios valores."""

    evaluated: int = 0
    issues: list[SeparatorIssue] = field(default_factory=list)
    has_groups: bool = False

    @property
    def ok(self) -> bool:
        """El separador es correcto si ninguna señal aparece en más del 20 % de las filas."""
        by_signal = Counter(issue.signal for issue in self.issues)
        return all(count / self.evaluated <= _MAX_FAILED_RATIO for count in by_signal.values())


def evaluate_separator(
    values: Iterable[str], kind: SeparatorKind, separator: str, field_name: str = "author",
) -> SeparatorEvaluation:
    """
    Evalúa un separador sobre las celdas de una columna con tres señales:
      - sub-segmentación: la celda tiene varios valores y quedaron juntos;
      - sobre-segmentación: se partió un nombre (quedan iniciales o apellidos sueltos);
      - pérdida de texto: el regex borra letras o números.

    Solo cuentan las celdas con evidencia clara de varios valores (hasta 200, repartidas en toda la
    columna). Si no hay ninguna no hay nada que evaluar, y el resultado es correcto.

    Raises:
        re.error: si el regex no compila.
    """
    rows = strong_values(values)
    if len(rows) > MAX_EVALUATED_ROWS:
        step = len(rows) / MAX_EVALUATED_ROWS
        rows = [rows[int(i * step)] for i in range(MAX_EVALUATED_ROWS)]

    evaluation = SeparatorEvaluation(
        evaluated=len(rows), has_groups=kind == "regex" and re.compile(separator).groups > 0,
    )
    for value in rows:
        tokens = apply_separator(value, kind, separator)
        if lost := _lost_text(value, kind, separator):
            evaluation.issues.append(SeparatorIssue(
                "text_loss", value, tokens, f"el regex borra texto del valor: {lost!r}",
            ))
        if detail := _over_segmented(tokens, field_name):
            evaluation.issues.append(SeparatorIssue("over_segmentation", value, tokens, detail))
        elif NO_SEPARATOR in value and not occurs(value, kind, separator):
            evaluation.issues.append(SeparatorIssue(
                "under_segmentation", value, tokens, f"la celda usa {NO_SEPARATOR!r} y el separador no aparece",
            ))
        elif detail := _under_segmented(tokens, field_name):
            evaluation.issues.append(SeparatorIssue("under_segmentation", value, tokens, detail))
    return evaluation


def _under_segmented(tokens: list[str], field_name: str) -> str:
    """Motivo si algún valor todavía tiene varios adentro; vacío si no."""
    if len(tokens) < 2:
        return "la celda no se dividió"
    for token in tokens:
        if any(len(apply_separator(token, "literal", sep)) > 1 for sep in (";", *set(data_symbols(token)))):
            return f"quedaron varios valores juntos en {truncate_text(token, 60)!r}"
        too_long = len(token) > _MAX_TOKEN_CHARS.get(field_name, 100)
        if too_long or (field_name == "author" and len(token.split()) > _MAX_AUTHOR_WORDS):
            return f"el valor {truncate_text(token, 60)!r} es demasiado largo para ser uno solo"
    return ""


def _over_segmented(tokens: list[str], field_name: str) -> str:
    """Motivo si se partieron valores que iban juntos; vacío si no."""
    if len(tokens) < 2:
        return ""
    fragments = [token for token in tokens if not re.search(r"\w", token) or _ONLY_INITIALS.match(token)]
    if field_name == "author" and len(fragments) / len(tokens) >= 0.3:
        return f"quedaron iniciales o fragmentos sueltos: {fragments[:4]}"
    if field_name == "author" and len(tokens) > 3 and all(len(token.split()) == 1 for token in tokens):
        return "todos los valores son una sola palabra: probablemente se separó el apellido del nombre"
    # "Pérez, Juan Carlos, Gómez, Ana María" separado por la coma: apellido, nombres, apellido, nombres
    if (
        field_name == "author" and len(tokens) > 3 and len(tokens) % 2 == 0
        and all(len(token.split()) == 1 for token in tokens[::2])
    ):
        return "los valores alternan apellido y nombres: se separó el apellido del nombre"
    if len([token for token in tokens if len(token) == 1]) / len(tokens) >= 0.3:
        return "quedaron letras sueltas"
    return ""


# ---------------------------------------------------------------------------
# Presentación (prompts y evidencia del HITL)
# ---------------------------------------------------------------------------

def truncate_text(text: str, max_chars: int = _MAX_VISIBLE_CHARS) -> str:
    """Acorta un texto para mostrarlo e indica cuánto falta."""
    return text if len(text) <= max_chars else f"{text[:max_chars]}... (+{len(text) - max_chars} caracteres)"


def visible_tokens(tokens: Sequence[str]) -> list[str]:
    """Primeros valores de una celda y cuántos quedan sin mostrar."""
    shown = [truncate_text(token, 80) for token in tokens[:_MAX_VISIBLE_TOKENS]]
    if len(tokens) > _MAX_VISIBLE_TOKENS:
        shown.append(f"... (+{len(tokens) - _MAX_VISIBLE_TOKENS} más)")
    return shown


def before_after(values: Sequence[str], kind: SeparatorKind, separator: str) -> list[dict[str, Any]]:
    """Antes y después de cada celda, listo para mostrar: `[{"original", "tokens"}]`."""
    return [
        {"original": truncate_text(value), "tokens": visible_tokens(apply_separator(value, kind, separator))}
        for value in values
    ]


_SIGNAL_LABELS = {
    "under_segmentation": "valores sin separar",
    "over_segmentation": "nombres partidos",
    "text_loss": "pérdida de texto",
}


def format_diagnosis(evaluation: SeparatorEvaluation, kind: SeparatorKind, separator: str) -> str:
    """Ficha diagnóstica de un separador: qué señales fallaron, en cuántas filas y con qué ejemplos."""
    lines = [f"Separador {kind} {separator!r} sobre {evaluation.evaluated} celdas con varios valores:"]
    if not evaluation.issues:
        lines.append("  - Sin problemas: ninguna celda quedó junta, partida o con texto perdido.")
    for signal, count in Counter(issue.signal for issue in evaluation.issues).most_common():
        lines.append(f"  - {_SIGNAL_LABELS[signal]}: {count}/{evaluation.evaluated} celdas")
        for issue in [issue for issue in evaluation.issues if issue.signal == signal][:2]:
            lines.append(f"      original : {truncate_text(issue.original)}")
            lines.append(f"      separado : {visible_tokens(issue.tokens)}")
            lines.append(f"      problema : {issue.detail}")
    if evaluation.has_groups:
        lines.append(
            "  - Aviso: el patrón tiene grupos de captura. El motor reemplaza todo lo que matchea, "
            "así que el texto del grupo se pierde. Usá lookahead o lookbehind para conservarlo."
        )
    return "\n".join(lines)
