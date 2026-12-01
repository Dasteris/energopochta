"""Russian notation for presentation; input and persisted precision stay separate."""
from decimal import Decimal


def display_number(value, decimals=0, compact=False, trim=False):
    if value is None:
        return '—'
    number = Decimal(str(value))
    if not number.is_finite():
        return '—'
    suffix = ''
    if compact:
        for scale, unit in ((1_000_000_000, 'млрд'), (1_000_000, 'млн'), (100_000, 'тыс.')):
            if abs(number) >= scale:
                divisor = 1000 if unit == 'тыс.' else scale
                number /= divisor
                suffix = ' ' + unit
                decimals = 1
                break
    displayed = f'{number:,.{decimals}f}'
    if trim and '.' in displayed:
        displayed = displayed.rstrip('0').rstrip('.')
    return displayed.replace(',', '\u202f').replace('.', ',') + suffix


def display_money(cents, compact=False):
    return display_number(Decimal(cents) / 100, 0 if compact else 2, compact, trim=True) + ' ₽'


DISPLAY_FILTERS = {'ru_number': display_number, 'money': display_money}
