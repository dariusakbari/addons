# License OPL-1. See the module manifest license key.
"""Helpers for Orderful's standard X12 transaction JSON.

The shape is the one published on Orderful's transaction reference pages:
``message.transactionSets[]`` with camelCase element names. It is not the
legacy OrderfulJSON dialect that suffixes every key with an element position.
"""
from datetime import date, datetime

TYPE_BY_CODE = {
    '850': '850_PURCHASE_ORDER',
    '855': '855_PURCHASE_ORDER_ACKNOWLEDGMENT',
    '856': '856_SHIP_NOTICE_MANIFEST',
    '810': '810_INVOICE',
}
CODE_BY_TYPE = {name: code for code, name in TYPE_BY_CODE.items()}

# X12 maxima used as a safety check. A partner guide may be stricter.
ELEMENT_LIMITS = {
    'purchase_order': 22,
    'invoice_number': 22,
    'shipment_id': 30,
    'product_id': 48,
}


def as_list(value):
    if not value:
        return []
    if isinstance(value, list):
        return value
    return [value]


def first_dict(value):
    for item in as_list(value):
        if isinstance(item, dict):
            return item
    return {}


def transaction_sets(payload):
    """Return the transaction sets inside an Orderful JSON document or poller item."""
    if not isinstance(payload, dict):
        return []
    candidates = []
    message = payload.get('message')
    if isinstance(message, dict):
        candidates.append(message)
    candidates.append(payload)
    for candidate in candidates:
        sets = candidate.get('transactionSets')
        if isinstance(sets, list):
            return [item for item in sets if isinstance(item, dict)]
    if 'beginningSegmentForPurchaseOrder' in payload or 'transactionSetHeader' in payload:
        return [payload]
    return []


def document_code(payload, transaction_set=None):
    """Return '850', '855', '856' or '810' when the payload says which document it is."""
    if isinstance(payload, dict):
        type_info = payload.get('type')
        if isinstance(type_info, dict) and type_info.get('name') in CODE_BY_TYPE:
            return CODE_BY_TYPE[type_info['name']]
        if isinstance(payload.get('transactionType'), str) and payload['transactionType'] in CODE_BY_TYPE:
            return CODE_BY_TYPE[payload['transactionType']]
    header = first_dict((transaction_set or {}).get('transactionSetHeader'))
    code = str(header.get('transactionSetIdentifierCode') or '')
    return code if code in TYPE_BY_CODE else ''


def product_id_pairs(segment):
    """Return ``(qualifier, value)`` pairs from a PO1, LIN or IT1 segment.

    Orderful repeats the pair as ``productServiceID`` then ``productServiceID1``,
    ``productServiceID2``, and so on.
    """
    if not isinstance(segment, dict):
        return []
    pairs = []
    qualifier = segment.get('productServiceIDQualifier')
    value = segment.get('productServiceID')
    if qualifier and value:
        pairs.append((str(qualifier), str(value)))
    index = 1
    while index <= 10:
        qualifier = segment.get(f'productServiceIDQualifier{index}')
        value = segment.get(f'productServiceID{index}')
        if not qualifier and not value:
            break
        if qualifier and value:
            pairs.append((str(qualifier), str(value)))
        index += 1
    return pairs


def apply_product_identifiers(segment, pairs):
    """Write identifier pairs using Orderful's unsuffixed-then-numeric key pattern."""
    for index, (qualifier, value) in enumerate(pairs):
        suffix = '' if index == 0 else str(index)
        segment[f'productServiceIDQualifier{suffix}'] = qualifier
        segment[f'productServiceID{suffix}'] = value
    return segment


def count_segments(transaction_set):
    """Count X12 segments represented by one transaction set, including ST and SE.

    A key ending in ``_loop`` is a loop, not a segment. Each object in any other
    list is one segment. This matches Orderful's published 850 example, which
    reports 17 included segments.
    """
    count = 0

    def walk(node):
        nonlocal count
        if isinstance(node, dict):
            for key, value in node.items():
                if key.endswith('_loop'):
                    for item in as_list(value):
                        walk(item)
                elif isinstance(value, list):
                    count += len(value)

    walk(transaction_set)
    return count


def finalize_trailer(transaction_set, control_number):
    """Set SE01 from the segment count and SE02 from the control number."""
    trailer = first_dict(transaction_set.get('transactionSetTrailer'))
    if not trailer:
        trailer = {}
        transaction_set['transactionSetTrailer'] = [trailer]
    trailer['transactionSetControlNumber'] = control_number
    trailer['numberOfIncludedSegments'] = str(count_segments(transaction_set))
    return transaction_set


def x12_date(value):
    """Format a date or datetime as CCYYMMDD. Return an empty string when there is no value."""
    if not value:
        return ''
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.strftime('%Y%m%d')
    text = str(value).strip()
    if len(text) >= 10 and text[4] == '-' and text[7] == '-':
        return text[:10].replace('-', '')
    digits = ''.join(character for character in text if character.isdigit())
    return digits[:8]


def parse_x12_date(value):
    text = x12_date(value)
    if len(text) != 8 or not text.isdigit():
        return False
    try:
        return datetime.strptime(text, '%Y%m%d').date()
    except ValueError:
        return False


def x12_time(value):
    if isinstance(value, datetime):
        return value.strftime('%H%M')
    return ''


def format_qty(quantity):
    text = f'{float(quantity):.4f}'.rstrip('0').rstrip('.')
    return text or '0'


def format_price(amount, decimal_places=2):
    """Format a unit price with a fixed number of decimals. 16.8 with 2 places is 16.80."""
    places = max(0, int(decimal_places))
    return f'{float(amount):.{places}f}'


def describe_document(payload):
    """Return ``(x12_code, source_label)`` for an Orderful payload.

    ``x12_code`` is the ST01 value when the payload is X12 JSON, otherwise empty.
    ``source_label`` is the Orderful type name when one was sent.
    """
    sets = transaction_sets(payload) if isinstance(payload, dict) else []
    transaction_set = sets[0] if sets else None
    raw = ''
    if isinstance(payload, dict):
        type_info = payload.get('type')
        if isinstance(type_info, dict) and type_info.get('name'):
            raw = str(type_info['name'])
        elif isinstance(payload.get('transactionType'), str):
            raw = str(payload['transactionType'])
    header = first_dict((transaction_set or {}).get('transactionSetHeader')) if transaction_set else {}
    code = str(header.get('transactionSetIdentifierCode') or '')
    if not code and raw:
        prefix = raw.split('_', 1)[0]
        if prefix.isdigit() and len(prefix) == 3:
            code = prefix
    return code, raw


def format_implied_decimals(amount, decimal_places):
    """Encode a monetary amount the way X12 N2 elements do: no decimal point."""
    factor = 10 ** int(decimal_places)
    minor = int(round(float(amount) * factor))
    return str(minor)


def party_loop(entity_code, partner, identification=None):
    """Build one N1 loop from a res.partner. Identification is ``(qualifier, code)`` or None."""
    party = {
        'entityIdentifierCode': entity_code,
        'name': (partner.name or '')[:60],
    }
    if identification and identification[0] and identification[1]:
        party['identificationCodeQualifier'] = identification[0]
        party['identificationCode'] = identification[1]
    loop = {'partyIdentification': [party]}
    street = ', '.join(part for part in (partner.street, partner.street2) if part)
    if street:
        loop['partyLocation'] = [{'addressInformation': street[:55]}]
    geo = {}
    if partner.city:
        geo['cityName'] = partner.city
    if partner.state_id and partner.state_id.code:
        geo['stateOrProvinceCode'] = partner.state_id.code
    if partner.zip:
        geo['postalCode'] = partner.zip
    if partner.country_id and partner.country_id.code:
        geo['countryCode'] = partner.country_id.code
    if geo:
        loop['geographicLocation'] = [geo]
    return loop


def read_parties(transaction_set):
    """Return a list of party dicts from ``N1_loop``. Non-segments are skipped."""
    parties = []
    loops = transaction_set.get('N1_loop')
    if not isinstance(loops, list):
        return parties
    for loop in loops:
        if not isinstance(loop, dict):
            continue
        party = first_dict(loop.get('partyIdentification'))
        if not party:
            continue
        location = first_dict(loop.get('partyLocation'))
        geo = first_dict(loop.get('geographicLocation'))
        parties.append({
            'entity': str(party.get('entityIdentifierCode') or ''),
            'name': party.get('name') or '',
            'qualifier': str(party.get('identificationCodeQualifier') or ''),
            'code': str(party.get('identificationCode') or ''),
            'street': location.get('addressInformation') or '',
            'city': geo.get('cityName') or '',
            'state': geo.get('stateOrProvinceCode') or '',
            'postal': geo.get('postalCode') or '',
            'country': geo.get('countryCode') or '',
        })
    return parties


def reference_map(transaction_set):
    """Return ``{qualifier: value}`` for the transaction set's REF segments.

    The first value wins when a qualifier is repeated. The raw list is also
    returned so nothing is dropped when the guide uses a repeated qualifier.
    """
    found = {}
    raw = []
    refs = transaction_set.get('referenceInformation')
    if not isinstance(refs, list):
        return found, raw
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        qualifier = str(ref.get('referenceIdentificationQualifier') or '')
        value = str(ref.get('referenceIdentification') or '')
        if not qualifier:
            continue
        raw.append((qualifier, value))
        found.setdefault(qualifier, value)
    return found, raw


def date_map(transaction_set):
    found = {}
    items = transaction_set.get('dateTimeReference')
    if not isinstance(items, list):
        return found
    for item in items:
        if not isinstance(item, dict):
            continue
        qualifier = str(item.get('dateTimeQualifier') or '')
        if qualifier and qualifier not in found:
            found[qualifier] = item.get('date') or ''
    return found


def description_from_pid(po1_loop):
    for pid_loop in as_list(po1_loop.get('PID_loop')):
        pid = first_dict(pid_loop.get('productItemDescription'))
        if pid.get('description'):
            return str(pid['description'])
    return ''
