# License OPL-1. See the module manifest license key.
"""SSCC-18 serial shipping container codes.

The body is 17 digits: one extension digit, the GS1 company prefix, and a
serial padded so the body is 17 digits. The 18th digit is the GS1 check digit.
The 856 mark adds the GS1 application identifier 00 in front, which is the
20-digit value on the Loblaw DSD tare.
"""
from odoo.addons.dt_edi_orderful.tools.gtin import _digits_only, gs1_check_digit


def build_sscc18(extension, company_prefix, serial):
    """Return the 18-digit SSCC, including the check digit."""
    extension = _digits_only(extension, 'Extension digit')
    if len(extension) != 1:
        raise ValueError('The SSCC extension digit must be one digit.')
    prefix = _digits_only(company_prefix, 'GS1 company prefix')
    if len(prefix) < 6 or len(prefix) > 10:
        raise ValueError('The GS1 company prefix must be 6 to 10 digits.')
    serial_text = _digits_only(serial, 'SSCC serial')
    serial_width = 16 - len(prefix)
    if len(serial_text) > serial_width:
        raise ValueError('The SSCC serial does not fit after the GS1 company prefix.')
    body = extension + prefix + serial_text.zfill(serial_width)
    if len(body) != 17:
        raise ValueError('The SSCC body must be 17 digits before the check digit.')
    return body + gs1_check_digit(body)


def sscc_mark(sscc18):
    """Application identifier 00 plus the 18-digit SSCC, for MAN02."""
    text = _digits_only(sscc18, 'SSCC')
    if len(text) != 18:
        raise ValueError('An SSCC mark needs an 18-digit SSCC.')
    return '00' + text
