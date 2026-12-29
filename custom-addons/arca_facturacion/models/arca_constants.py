"""Shared ARCA codes and formatting helpers."""

import re

IVA_CODES = [
    ("3", "0%"),
    ("4", "10,5%"),
    ("5", "21%"),
    ("6", "27%"),
    ("8", "5%"),
    ("9", "2,5%"),
]
RECEPTOR = [
    ("1", "IVA Responsable Inscripto"),
    ("4", "IVA Sujeto Exento"),
    ("5", "Consumidor Final"),
    ("6", "Responsable Monotributo"),
    ("7", "Sujeto No Categorizado"),
    ("13", "Monotributista Social"),
    ("16", "Monotributo Trabajador Independiente Promovido"),
]
TIPOS = [
    ("1", "Factura A"),
    ("2", "Nota de débito A"),
    ("3", "Nota de crédito A"),
    ("6", "Factura B"),
    ("7", "Nota de débito B"),
    ("8", "Nota de crédito B"),
    ("11", "Factura C"),
    ("12", "Nota de débito C"),
    ("13", "Nota de crédito C"),
]
RATE = {"3": 0, "4": 10.5, "5": 21, "6": 27, "8": 5, "9": 2.5}


def digits(value):
    """Return only the decimal digits in a value."""
    return re.sub(r"\D", "", value or "")


def valid_cuit(value):
    """Check the Argentine CUIT checksum using its ten standard weights."""
    value = digits(value)
    if len(value) != 11:
        return False
    check = (
        11
        - sum(
            int(value[index]) * weight
            for index, weight in enumerate((5, 4, 3, 2, 7, 6, 5, 4, 3, 2))
        )
        % 11
    )
    check = 0 if check == 11 else 9 if check == 10 else check
    return check == int(value[-1])
