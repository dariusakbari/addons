# License OPL-1. See the module manifest license key.
"""GS1 identifier helpers.

These functions are pure: they do not touch the Odoo registry, the network,
or any partner-specific code list.
"""
import re

_DIGITS = re.compile(r'\d+')


def gs1_check_digit(digits):
    """Return the GS1 mod-10 check digit for a numeric string that does not already include it.

    The rightmost digit is position 1 and is weighted by 3. Even positions are weighted by 1.
    """
    if not isinstance(digits, str) or not digits.isdigit():
        raise ValueError('GS1 check digit input must be a string of digits.')
    total = 0
    for position, character in enumerate(reversed(digits)):
        weight = 3 if position % 2 == 0 else 1
        total += int(character) * weight
    return str((10 - (total % 10)) % 10)


def _digits_only(value, label):
    if value is None:
        raise ValueError(f'{label} is required.')
    text = str(value).strip().replace(' ', '').replace('-', '')
    if not text.isdigit():
        raise ValueError(f'{label} must contain only digits.')
    return text


def upc_a_to_gtin14(upc, indicator='1'):
    """Build a GTIN-14 from a UPC-A.

    A UPC-A is a GTIN-12. The GTIN-14 body is the indicator digit, the leading
    zero that lifts a GTIN-12 up to the GTIN-14 data length, and the first 11
    digits of the UPC-A. The UPC check digit is verified and then replaced by
    a new GS1 mod-10 check digit over that 13-digit body.

    Example: UPC-A 990497300014 with indicator 1 is GTIN-14 10990497300011.
    """
    upc_digits = _digits_only(upc, 'UPC-A')
    if len(upc_digits) != 12:
        raise ValueError('UPC-A must be 12 digits.')
    indicator_digits = _digits_only(indicator, 'Indicator digit')
    if len(indicator_digits) != 1:
        raise ValueError('The GTIN-14 indicator must be a single digit from 0 to 9.')
    expected = gs1_check_digit(upc_digits[:11])
    if upc_digits[11] != expected:
        raise ValueError('UPC-A check digit is not valid.')
    body = indicator_digits + '0' + upc_digits[:11]
    return body + gs1_check_digit(body)
