"""Custom SQLAlchemy column types.

``FixedDecimal`` enforces fixed-precision decimal storage for all money and
cost values:
  * On PostgreSQL it uses native ``NUMERIC(precision, scale)``.
  * On SQLite (local dev / unit tests) it stores exact quantized decimal
    strings in ``TEXT`` so SQLite never converts money through IEEE-754 floats.
  * Python ``float`` values are rejected on bind so callers must pass
    ``Decimal`` (or exact numeric strings).
"""

from decimal import Decimal, InvalidOperation
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator


class FixedDecimal(TypeDecorator[Decimal]):
    impl = sa.Numeric
    cache_ok = True

    def __init__(self, precision: int, scale: int) -> None:
        if precision <= 0 or scale < 0 or scale >= precision:
            raise ValueError(f"Invalid FixedDecimal({precision}, {scale})")
        self.precision = precision
        self.scale = scale
        self._quantum = Decimal(10) ** -scale
        self._max_abs = Decimal(10) ** (precision - scale)
        super().__init__(precision=precision, scale=scale, asdecimal=True)

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(
                sa.Numeric(self.precision, self.scale, asdecimal=True)
            )
        return dialect.type_descriptor(sa.Text())

    def _coerce(self, value: Any) -> Decimal:
        if isinstance(value, bool) or isinstance(value, float):
            raise TypeError(
                "Floating-point values are not permitted for fixed-precision "
                "financial amounts; pass Decimal instead."
            )
        try:
            dec = value if isinstance(value, Decimal) else Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Invalid decimal value: {value!r}") from exc

        if not dec.is_finite():
            raise ValueError(f"Non-finite decimal value is not permitted: {value!r}")

        exponent = dec.as_tuple().exponent
        if isinstance(exponent, int) and -exponent > self.scale:
            # Allow trailing zeros (e.g. Decimal("10.500") == Decimal("10.50"))
            # only if normalizing keeps the scale within bounds.
            normalized = dec.normalize()
            norm_exp = normalized.as_tuple().exponent
            if isinstance(norm_exp, int) and -norm_exp > self.scale:
                raise ValueError(
                    f"Decimal value {dec} exceeds maximum scale of {self.scale}"
                )

        quantized = dec.quantize(self._quantum)
        if abs(quantized) >= self._max_abs:
            raise ValueError(
                f"Decimal value {quantized} exceeds FixedDecimal({self.precision}, {self.scale})"
            )
        return quantized

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        quantized = self._coerce(value)
        if dialect.name == "postgresql":
            return quantized
        return format(quantized, f".{self.scale}f")

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
        return dec.quantize(self._quantum)
