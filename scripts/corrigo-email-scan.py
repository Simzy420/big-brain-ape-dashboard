#!/usr/bin/env python3
"""Corrigo email scanner (replaces the old SuperGrok scanner, last run 2026-10-23).

Input: a JSON file of Gmail messages fetched by the routine through the Gmail
connector (read_email output objects: id, threadId, from, subject, date, body,
optional htmlBody), either a list or {"messages": [...]}.

Adds NEW work-order assignment emails ("The new <priority> work order #X
received from <customer>") to work-orders.json with status "inbox", using the
same fields the old scanner wrote. Skips WOs already in work-orders.json or
corrigo-overrides.json. Identity is the work-order number (normalized), never
the source message id, so a second email for the same number is not added.
Renames and removals in the overrides file count too.
and skips every non-assignment email (reminders, invoices, recalls, chats)
except a paid notice. When a Corrigo email says the invoice/work order has
been paid, the matching WO is created or updated with status "paid" (invoice
number, amount, date, customer, site) so the app's Paid tab can pick it up.
A paid WO is not left as "inbox" or "sent_to_corrigo". Updating a work order
that was already submitted keeps the fields the app's Corrigo Receipt reads
(hours, rate, materials, photos, dates, Corrigo totals) and any invoice link.
Auto-added rows leave handledBy unset. A paid update never writes handledBy,
so a name another bot already set stays put. The label above the NTE is only
for a bot that personally set that field.
New rows also get addedBy "Corrigo Bot" so the app can show which bot added them.

Usage:  python3 scripts/corrigo-email-scan.py emails.json [--dry-run] [--push]
Prints "NO_NEW_WOS" when nothing is added (the routine stays quiet then).
"""
import json, re, sys, subprocess, datetime, os

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADDED_BY = 'Corrigo Bot'
SENDERS = ('garysims60@msn.com', 'alerts@am.corrigopro.com')
ASSIGN_RE = re.compile(r'\bThe new (.+?) work order #\s*([A-Z0-9][A-Z0-9.\-]+?)\s+received from\s+(.+?)\s*$', re.I)
WO_RE = re.compile(r'\b[1IJ]\d{6,8}-\d{3,6}(?:\.\d{1,3})*\b', re.I)
PAID_SUBJ_RE = re.compile(r'\b(?:has been paid|payment (?:has been )?(?:received|issued|processed|made)|invoice\b.{0,40}\bpaid)\b', re.I)
PAID_BODY_RE = re.compile(r'\bthis invoice (?:has been|was|is) paid\b|-\s*Paid\b', re.I)
INVOICE_URL_RE = re.compile(r'https://am-desktop\.corrigopro\.com/Invoicing#!/start/invoice\?woId=\d+', re.I)
# Fields the Corrigo Receipt modal shows. A paid update must not blank these.
RECEIPT_FIELDS = (
    'hours', 'rate', 'materialsCost', 'invoiceNumber', 'invoiceTotal',
    'dateStarted', 'dateCompleted', 'sentAt', 'workDescription', 'comment',
    'photos', 'photo', 'location', 'repairCategory', 'repairCode',
    'submittedBy', 'corrigoWoNumber', 'corrigoLabor', 'corrigoMaterial',
    'corrigoTotal', 'corrigoUrl', 'cruChatScreenshotUrl', 'corrigoProofUrl',
)


def norm_strict(n):
    return re.sub(r'\s+', '', re.sub('[\u2010-\u2015\u2212]', '-', str(n or ''))).upper()


def norm_wo(n):  # same rule as the app's normWo()
    return re.sub(r'^[1IJ](?=\d)', '*', norm_strict(n))


def field(body, label, multiline_next=False):
    """Value after 'Label:' on the same line, or on the next non-empty line.

    Corrigo often puts the label and the value on separate lines. An empty
    label line always falls forward to the next non-empty line. multiline_next
    is kept for existing callers; it no longer gates that fallback.
    """
    m = re.search(r'^\s*' + re.escape(label) + r':?[ \t]*(.*)$', body, re.M | re.I)
    if not m:
        return None
    v = m.group(1).strip()
    if v:
        return v
    rest = body[m.end():].lstrip('\r\n')
    for line in rest.splitlines():
        if line.strip():
            return line.strip()
    return None



def place_from_wo(wo):
    if not isinstance(wo, dict):
        return ''
    prop = ' '.join(str(wo.get('property') or wo.get('requestedBy') or '').split()).strip()
    loc = ' '.join(str(wo.get('location') or '').split()).strip()
    states = {'ID': 'Idaho', 'WY': 'Wyoming', 'UT': 'Utah', 'MT': 'Montana', 'NV': 'Nevada', 'OR': 'Oregon', 'WA': 'Washington', 'CO': 'Colorado'}
    city = ''
    m = re.search(r',\s*([A-Za-z][A-Za-z .\'-]+),\s*([A-Z]{2})\b', loc)
    if m:
        name = ' '.join(w.capitalize() for w in m.group(1).split())
        city = name + ', ' + states.get(m.group(2), m.group(2))
    street = loc.split(',')[0].strip() if loc else ''
    if prop and city:
        return 'at the ' + prop + ' church' + ((' at ' + street) if street else '') + ' in ' + city
    if prop:
        return 'at ' + prop
    if city and street:
        return 'at ' + street + ' in ' + city
    if loc:
        return 'at ' + loc
    return ''


def prewritten_description(text, wo=None):
    """Past-tense work note from the job's problem text, location, and category (no API calls)."""
    t = re.sub(r'_{3,}', ' ', text or '')
    t = re.sub(r'^\s*[^\n]*>[^\n]*\n(?:[^\n]*\n)?', '', t.strip() + '\n') if '>' in t else t
    t = re.sub(r'^(?:[^:\n]{1,40}:){1,3}\s*', '', t.strip())
    t = re.sub(r'^Description:\s*', '', t).strip().strip('\u201c\u201d"').strip()
    t = re.sub(r'\s+', ' ', t).strip()
    t = re.sub(r'^FIR\s*[-—]\s*Title:\s*', '', t, flags=re.I).strip()
    low = t.lower()
    parts = []
    where = place_from_wo(wo)
    at = (' ' + where) if where else ''
    if ('roof' in low and re.search(r'inspect|inspection', low)) or 'roofing inspection' in low:
        parts.append('I completed the roof inspection' + at + '.')
        chk = []
        if 'leak' in low: chk.append('existing and potential leaks')
        if re.search(r'shingle|tile|membrane', low): chk.append('damaged or missing shingles')
        if re.search(r'flashing|seal|pipe|vent|penetration', low): chk.append('the flashing and seals around the pipes, vents, and other roof penetrations')
        if chk:
            parts.append('I looked for ' + (', '.join(chk[:-1]) + ', and ' + chk[-1] if len(chk) > 1 else chk[0]) + '.')
        if re.search(r'gutter|downspout|drainage', low):
            parts.append('I checked the gutters and downspouts for blockages and confirmed they drain properly.')
        if re.search(r'immediate repair|winter weather', low):
            parts.append('I addressed anything that needed immediate repair to prevent winter weather damage.')
    elif re.search(r'faucet', low):
        parts.append('I repaired the leaky faucet' + at + '.')
        if re.search(r'carpet|seep|adjacent', low):
            parts.append('I stopped the leak and checked the surrounding area to confirm it was no longer getting wet.')
        else:
            parts.append('I checked the fixture and the area around it to confirm the leak had stopped.')
    elif 'leak' in low:
        parts.append('I investigated and repaired the reported leak' + at + '.')
        parts.append('I found the source of the leak, completed the repair, and checked the area to confirm it was no longer leaking.')
    if not (parts and 'roof inspection' in parts[0].lower()):
        if 'gutter' in low and 'repair' in low:
            parts.append('I cleaned out the gutters and downspouts' + at + ', repaired the damaged gutter sections, and made sure they drain properly.')
        elif 'gutter' in low:
            parts.append('I cleaned out the gutters and downspouts' + at + ' and made sure they drain properly.')
    if not parts:
        first = re.split(r'(?<=[.!?])\s', t)[0].strip().rstrip('.') if t else ''
        if first:
            parts.append('I completed the requested work' + at + ': ' + first[0].lower() + first[1:] + '.')
        else:
            parts.append('I completed the requested work' + (at or '') + '.')
        parts.append('I checked the area when the work was finished.')
    return ' '.join(parts)



def short_date_summary(t):
    import re
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{2,4})', str(t or ''))
    if not m: return ''
    return '%02d/%02d/%s' % (int(m.group(1)), int(m.group(2)), str(m.group(3))[-2:])

def clip_job_text(text):
    import re
    t = re.sub(r'\s+', ' ', str(text or '')).strip().strip('"\u201c\u201d')
    t = re.split(r'\b(?:Ops Manager|Exterior Lock Box|Interior Lock Box|Alarm Code|For assistance|If you have any questions|All dates and times|Your CorrigoPro|Unsubscribe)\b', t, maxsplit=1, flags=re.I)[0].strip(' :;-')
    t = re.sub(r'^(?:[A-Za-z][\w/ &-]{0,40}:){1,4}\s*', '', t)
    t = re.sub(r'^Description:\s*', '', t, flags=re.I).strip().strip('"\u201c\u201d')
    return t.strip()

def extract_job_description(body, description=None):
    import re
    body = body or ''
    m = re.search(r'(?:^|\n)Description:\s*(.+?)(?:\nDetails\b|\nPriority:|\nAccept/Reject|\nOn-Site|\nComplete By|\nNote\n|\nNTE:|\Z)', body, re.S|re.I)
    if m:
        dd = clip_job_text(m.group(1))
        if dd and len(dd) > 8: return dd
    m = re.search(r'Expanded Work Description:\s*(.+?)(?:\n\s*\n|\Z)', body, re.S)
    if m:
        dd = clip_job_text(m.group(1))
        if dd and len(dd) > 8: return dd
    m = re.search(r'\nProblem\n_+\n(.*?)\nDetails\n', body, re.S)
    if m:
        dd = clip_job_text(re.sub(r'^.*?>\s*', '', m.group(1), flags=re.S))
        dd = re.sub(r'^Description:\s*', '', dd, flags=re.I).strip()
        if dd and len(dd) > 8: return dd
    return clip_job_text(description or '') or None

def build_email_summary(row):
    """Plain-English 2-3 sentence email summary. No AI. Omit missing fields."""
    import re
    body = row.get('emailContent') or ''
    jd = row.get('emailJobDescription') or extract_job_description(body, row.get('description'))
    parts = []
    if jd:
        sents = re.split(r'(?<=[.!?])\s+', jd.strip())
        lead = sents[0].rstrip('.')
        blob = lead + '.'
        if len(sents) > 1 and len(sents[0]) < 90:
            blob = lead + '. ' + sents[1].rstrip('.') + '.'
        if len(blob) > 160:
            blob = blob[:160].rsplit(' ', 1)[0].rstrip(',;:.') + '.'
        parts.append(blob)
    nte = row.get('estimatedAmount')
    if nte in (None, '', 0, '0'):
        m = re.search(r'NTE:\s*\$([\d,]+(?:\.\d+)?)', body) or re.search(r'DO NOT EXCEED[^$]*\$([\d,]+(?:\.\d+)?)', body)
        nte = float(m.group(1).replace(',','')) if m else None
    else:
        try: nte = float(nte)
        except: nte = None
    if nte is not None:
        parts.append('NTE is $%s (labor and materials).' % ('{:,.2f}'.format(nte)))
    def _d(*keys, label=None):
        for k in keys:
            v = row.get(k)
            if v and 'DO NOT EXCEED' not in str(v):
                sd = short_date_summary(v)
                if sd: return sd
        if label:
            return short_date_summary(field(body, label, True) or '')
        return ''
    ab = _d('acceptBy', label='Accept/Reject By')
    cb = _d('completeBy', label='Complete By')
    if ab: parts.append('Accept or decline by %s.' % ab)
    if cb: parts.append('Complete by %s.' % cb)
    if re.search(r'(?:photo|picture)s?\s+(?:of|required|needed|must)|please\s+(?:take|attach|provide|upload)\s+(?:a\s+)?(?:photo|picture)', body, re.I):
        parts.append('Photos of the work are required.')
    has_lb = False
    if re.search(r'LockBox\s*Code\s*:\s*\S+', body, re.I):
        has_lb = True
    for m in re.finditer(r'Lock\s*Box[^:\n]*:\s*(.*)$', body, re.M | re.I):
        v = m.group(1).strip()
        if not v:
            # value may be on the next non-empty line
            rest = body[m.end():].lstrip('\r\n')
            for line in rest.splitlines():
                if line.strip():
                    v = line.strip(); break
        if v and len(v) > 2 and not re.match(r'^(?:info:?|Interior Lock Box.*|Exterior Lock Box.*|Alarm Code.*)?$', v, re.I):
            has_lb = True; break
    if has_lb:
        parts.append('Lock box info is listed in the email.')
    return ' '.join(parts).strip() or None


def parse(msg):
    body = (msg.get('body') or '').replace('\r\n', '\n')
    subj = msg.get('subject') or ''
    sm = ASSIGN_RE.search(subj)
    num = sm.group(2).rstrip('.') if sm else None
    m = re.search(r'WORK ORDER #\s*(\S+)', body)
    if m and not num:
        num = m.group(1)
    # Date Created: the NTE banner ("DO NOT EXCEED ...") sits on the label line
    # or on the next line, and the date follows. Skip non-date lines to find it.
    created = None
    date_re = re.compile(r'(\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2} [AP]M)')
    m = re.search(r'^\s*Date Created:[ \t]*(.*)$', body, re.M | re.I)
    if m:
        lines = [m.group(1)] + body[m.end():].splitlines()
        for line in lines:
            s = line.strip()
            if not s:
                continue
            hit = date_re.match(s)
            if hit:
                created = hit.group(1)
                break
            # Don't walk into later sections and pick up On-Site / Complete dates.
            if s.upper().startswith('IF YOU BELIEVE') or re.match(r'^(?:Customer|Name|Problem|Details)\b', s, re.I):
                break
    banner = field(body, 'Date Created')
    # field() returns the text beside the label. When that text is the banner
    # it belongs in `date`. If the fallback landed on the date itself, keep
    # the DO NOT EXCEED line instead (older rows store the banner there).
    if banner and date_re.match(banner.strip()):
        banner = None
        if m:
            for line in [m.group(1)] + body[m.end():].splitlines():
                s = line.strip()
                if s and 'DO NOT EXCEED' in s.upper():
                    banner = s
                    break
    nte = None
    m = re.search(r'NTE:\s*\$([\d,]+(?:\.\d+)?)', body) or re.search(r'DO NOT EXCEED[^$]*\$([\d,]+(?:\.\d+)?)', body)
    if m:
        nte = float(m.group(1).replace(',', ''))
    problem = None
    m = re.search(r'\nProblem\n(.*?)\nDetails\n', body, re.S)
    if m:
        problem = m.group(1).strip('\n')
    m = re.search(r'Expanded Work Description:\s*(.*?)\n\s*\n', body, re.S)
    expanded = m.group(1).strip() if m else None
    req = field(body, 'Requested By')
    mt = re.search(r'Customer\n_+\nName:\s*(.+)', body)
    row = {
        'number': num,
        'estimatedAmount': nte,
        'location': field(body, 'Site Address'),
        'requestedBy': req,
        'serviceContact': field(body, 'Service Contact Manager'),
        'ivrCode': field(body, 'IVR code'),
        'description': ('_' * 32 + '\n' + problem) if problem and not problem.startswith('_') else problem,
        'workDescription': expanded,
        'priority': field(body, 'Priority', True),
        'onSiteBy': field(body, 'On-Site By', True),
        'completeBy': field(body, 'Complete By', True),
        'acceptBy': field(body, 'Accept/Reject By', True),
        'dateCreated': created,
        'property': field(body, 'Property'),
        'customer': (mt.group(1).strip() if mt else (sm.group(3).strip() if sm else None)),
        'date': banner,  # old scanner stored the text beside "Date Created:" here
        'type': field(body, 'Type', True),
        'status': 'inbox',
        'addedBy': ADDED_BY,
        'prewrittenDescription': None,
        'emailJobDescription': None,  # filled below
        'emailSummary': None,
        'bidAmount': None,
        'completedSummary': None,
        'photo': None,
        'timestamp': datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).isoformat(),
        'id': 'wo_real_' + re.sub(r'[^A-Za-z0-9]', '_', num or ''),
        'gmailMsgId': msg.get('id'),
        'gmailThreadId': msg.get('threadId'),
        'emailSubject': subj,
        'emailContent': msg.get('body') or '',
        'emailHtml': msg.get('htmlBody') or '',
        'corrigoUrl': None,
    }
    row['prewrittenDescription'] = prewritten_description(problem or expanded or '', row)
    row['emailJobDescription'] = extract_job_description(body, row.get('description'))
    row['emailSummary'] = build_email_summary(row)
    return row





def is_paid_notice(subj, body):
    """Corrigo paid mail, not a dispute that only mentions reviewing for payment."""
    subj, body = subj or '', body or ''
    if PAID_SUBJ_RE.search(subj):
        return True
    if PAID_BODY_RE.search(body):
        return True
    if re.search(r'\bpayment (?:has been )?(?:received|issued|processed|made)\b', body, re.I) and re.search(r'\binvoice\b', body, re.I):
        return True
    return False


def next_block(body, label):
    m = re.search(r'(?:^|\n)\s*' + re.escape(label) + r'\s*\n+\s*(.+)', body or '', re.I)
    if not m:
        return None
    v = m.group(1).strip()
    if not v or v.lower() in ('space', 'site', 'customer', 'nte', 'invoice', 'total'):
        return None
    return v


def money_after(body, label):
    m = re.search(r'(?:^|\n)\s*' + re.escape(label) + r'\s*\n+\s*\$([\d,]+(?:\.\d+)?)', body or '', re.I)
    if not m:
        return None
    return float(m.group(1).replace(',', ''))


def wo_number_from(subj, body):
    subj, body = subj or '', body or ''
    for text in (subj, body):
        m = re.search(r'work order #\s*([A-Z0-9][A-Z0-9.\-]+)', text, re.I)
        if m:
            num = norm_strict(m.group(1).rstrip('.'))
            if WO_RE.fullmatch(num):
                return num
        m = re.search(r'(?:^|\n)\s*WO\s+([A-Z0-9][A-Z0-9.\-]+)', text, re.I)
        if m:
            num = norm_strict(m.group(1).rstrip('.'))
            if WO_RE.fullmatch(num):
                return num
        found = WO_RE.findall(norm_strict(text))
        if found:
            return found[0]
    return None


def parse_paid(msg):
    body = (msg.get('body') or '').replace('\r\n', '\n')
    subj = msg.get('subject') or ''
    amount = money_after(body, 'Total')
    nte = money_after(body, 'NTE')
    paid_line = re.search(r'(\d{1,2}/\d{1,2}/\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?\s*[AP]M)?)\s*-\s*Paid\b', body, re.I)
    work = re.search(r'Work Done Description:\s*(.+)', body, re.I)
    return {
        'number': wo_number_from(subj, body),
        'invoiceAmount': amount,
        'invoiceNumber': next_block(body, 'Invoice #'),
        'invoiceDate': next_block(body, 'Invoice Date'),
        'paidDate': paid_line.group(1).strip() if paid_line else None,
        'paidAt': msg.get('date') or None,
        'customer': next_block(body, 'Customer'),
        'location': next_block(body, 'Site'),
        'nte': nte,
        'workDone': work.group(1).strip() if work else None,
        'emailSubject': subj,
        'emailContent': body,
        'emailHtml': msg.get('htmlBody') or '',
        'gmailMsgId': msg.get('id'),
        'gmailThreadId': msg.get('threadId'),
    }


def _blank(v):
    return v is None or v == '' or v == [] or v == {}


def invoice_url(*texts):
    """Corrigo invoice link, including the angle-bracket form in plain-text mail."""
    for t in texts:
        if not t:
            continue
        m = INVOICE_URL_RE.search(str(t).replace('&amp;', '&'))
        if m:
            return m.group(0)
    return None


def apply_paid(row, info):
    """Mark a work-orders.json row paid. Returns True when something changed.

    Receipt fields already on the row (from Submitted) are kept. A later paid
    email whose plain text dropped the invoice URL does not replace a copy
    that still has that link.
    """
    changed = False
    kept = {k: row[k] for k in RECEIPT_FIELDS if k in row and not _blank(row.get(k))}

    def setf(key, val, overwrite=False):
        nonlocal changed
        if val is None or val == '':
            return
        if overwrite or row.get(key) in (None, '', []):
            if row.get(key) != val:
                row[key] = val
                changed = True

    if row.get('status') != 'paid':
        row['status'] = 'paid'
        changed = True
    # handledBy is personal to whichever bot set it. A paid notice must not
    # fill it in or replace a name that is already there.
    if not str(row.get('addedBy') or '').strip():
        row['addedBy'] = ADDED_BY
        changed = True
    if row.get('corrigoStatus') != 'Paid':
        row['corrigoStatus'] = 'Paid'
        changed = True
    setf('invoiceAmount', info.get('invoiceAmount'), True)
    setf('paidAmount', info.get('invoiceAmount'), True)
    setf('invoiceDate', info.get('invoiceDate'), True)
    setf('paidDate', info.get('paidDate'), True)
    setf('paidAt', info.get('paidAt'), True)
    setf('invoiceNumber', info.get('invoiceNumber'))
    setf('customer', info.get('customer'))
    setf('location', info.get('location'))
    setf('paidEmailSubject', info.get('emailSubject'), True)
    new_body = info.get('emailContent')
    old_paid = row.get('paidEmailContent')
    if not (new_body and old_paid and invoice_url(old_paid) and not invoice_url(new_body)):
        setf('paidEmailContent', new_body, True)
    setf('paidGmailMsgId', info.get('gmailMsgId'), True)
    if info.get('invoiceAmount') is not None and row.get('corrigoTotal') in (None, '', 0):
        row['corrigoTotal'] = info['invoiceAmount']
        changed = True
    if info.get('workDone') and not row.get('workDescription'):
        row['workDescription'] = info['workDone']
        changed = True
    for k, v in kept.items():
        if _blank(row.get(k)):
            row[k] = v
            changed = True
    url = invoice_url(info.get('emailContent'), info.get('emailHtml'), row.get('emailContent'), row.get('paidEmailContent'))
    if url and _blank(row.get('corrigoUrl')):
        row['corrigoUrl'] = url
        changed = True
    return changed


def new_paid_row(info):
    num = info['number']
    amount = info.get('invoiceAmount')
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).isoformat()
    return {
        'number': num,
        'estimatedAmount': info.get('nte'),
        'location': info.get('location'),
        'requestedBy': None,
        'serviceContact': None,
        'ivrCode': None,
        'description': info.get('workDone') or 'Invoice paid',
        'workDescription': info.get('workDone'),
        'priority': None,
        'onSiteBy': None,
        'completeBy': None,
        'acceptBy': None,
        'dateCreated': None,
        'property': None,
        'customer': info.get('customer'),
        'date': None,
        'type': None,
        'status': 'paid',
        'corrigoStatus': 'Paid',
        'addedBy': ADDED_BY,
        'invoiceNumber': info.get('invoiceNumber'),
        'invoiceAmount': amount,
        'paidAmount': amount,
        'invoiceDate': info.get('invoiceDate'),
        'paidDate': info.get('paidDate'),
        'paidAt': info.get('paidAt'),
        'corrigoTotal': amount,
        'prewrittenDescription': None,
        'emailJobDescription': info.get('workDone'),
        'emailSummary': None,
        'bidAmount': None,
        'completedSummary': None,
        'photo': None,
        'timestamp': now,
        'id': 'wo_paid_' + re.sub(r'[^A-Za-z0-9]', '_', num or ''),
        'gmailMsgId': info.get('gmailMsgId'),
        'gmailThreadId': info.get('gmailThreadId'),
        'emailSubject': info.get('emailSubject'),
        'emailContent': info.get('emailContent') or '',
        'emailHtml': info.get('emailHtml') or '',
        'paidEmailSubject': info.get('emailSubject'),
        'paidEmailContent': info.get('emailContent') or '',
        'paidGmailMsgId': info.get('gmailMsgId'),
        'corrigoUrl': invoice_url(info.get('emailContent'), info.get('emailHtml')),
    }


def wo_keys(row):
    """Normalized work-order numbers on a row. Message ids are not identity."""
    out = set()
    if not isinstance(row, dict):
        return out
    for field in ('number', 'corrigoWoNumber'):
        if row.get(field):
            out.add(norm_wo(row[field]))
    return out


def number_known(rows, number):
    """True when this work-order number is already stored, whatever message id it came from."""
    k = norm_wo(number)
    if not k:
        return False
    return any(k in wo_keys(row) for row in rows)


def matching_wos(wos, number):
    k = norm_wo(number)
    if not k:
        return []
    return [w for w in wos if k in wo_keys(w)]


def known_numbers():
    known, removed = set(), set()
    wos = json.load(open(os.path.join(REPO, 'work-orders.json')))
    for w in wos:
        for k in ('number', 'corrigoWoNumber'):
            if w.get(k):
                known.add(norm_wo(w[k]))
    try:
        ov = json.load(open(os.path.join(REPO, 'corrigo-overrides.json')))
        ov = ov.get('overrides', ov) if isinstance(ov, dict) else ov
    except FileNotFoundError:
        ov = []
    for o in ov:
        for n in (o.get('number'), o.get('renameTo'), (o.get('wo') or {}).get('number')):
            if n:
                known.add(norm_wo(n))
                if o.get('removed'):
                    removed.add(norm_wo(n))
    return wos, known, removed


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    dry, push = '--dry-run' in sys.argv, '--push' in sys.argv
    data = json.load(open(args[0]))
    msgs = data.get('messages', data) if isinstance(data, dict) else data
    wos, known, removed = known_numbers()
    msgs = sorted(msgs, key=lambda m: m.get('date') or '')
    added, paid_new, paid_updated, notes = [], [], [], []
    for msg in msgs:
        subj = msg.get('subject') or ''
        frm = (msg.get('from') or '').lower()
        body = msg.get('body') or ''
        if not any(s in frm for s in SENDERS) or 'alerts@am.corrigopro.com' not in body + frm:
            continue
        if is_paid_notice(subj, body):
            info = parse_paid(msg)
            n = info.get('number')
            if not n:
                notes.append('paid email missing WO number: ' + subj)
                continue
            k = norm_wo(n)
            matches = matching_wos(wos, n)
            if matches:
                changed = False
                for w in matches:
                    if apply_paid(w, info):
                        changed = True
                if changed:
                    paid_updated.append(matches[0].get('number') or n)
                known.add(k)
                continue
            if k in removed:
                notes.append('paid email for removed WO %s (not added)' % n)
                continue
            row = new_paid_row(info)
            wos.append(row)
            known.add(k)
            paid_new.append(row)
            continue
        if not ASSIGN_RE.search(subj):
            nums = WO_RE.findall(subj)
            if nums and re.search(r'waiting for your arrival|will be overdue', subj, re.I) \
                    and norm_wo(nums[0]) not in known:
                notes.append('reminder for unknown WO %s (not added; no assignment email)' % nums[0])
            continue
        row = parse(msg)
        n = row['number']
        if not n or not WO_RE.fullmatch(norm_strict(n)):
            notes.append('could not read WO number from: ' + subj)
            continue
        k = norm_wo(n)
        # A different gmailMsgId for the same WO number is still the same job.
        if k in removed or number_known(wos, n) or number_known(added, n):
            continue
        known.add(k)
        added.append(row)
    path = os.path.join(REPO, 'work-orders.json')
    # Re-read before deciding. Another scan may have stored this number under a
    # different message id since this process loaded the file.
    on_disk = json.load(open(path))
    fresh_added = []
    for row in added:
        if number_known(wos, row.get('number')) or number_known(on_disk, row.get('number')) or number_known(fresh_added, row.get('number')):
            continue
        fresh_added.append(row)
    added = fresh_added
    for n in notes:
        print('NOTE:', n)
    for r in paid_new:
        print('PAID NEW: %s | %s | %s | invoice %s | $%s | %s' % (r['number'], r.get('customer'), r.get('location'),
              r.get('invoiceNumber'), r.get('invoiceAmount'), r.get('invoiceDate')))
    for n in paid_updated:
        print('PAID UPDATE: %s' % n)
    for r in added:
        print('NEW: %s | %s | %s | NTE %s | on-site by %s' % (r['number'], r['property'] or r['requestedBy'],
              r['location'], r['estimatedAmount'], r['onSiteBy']))
    if not added and not paid_new and not paid_updated:
        print('NO_NEW_WOS')
        return
    if dry:
        print('DRY_RUN: %d new WO(s), %d paid new, %d paid updated, nothing written' % (len(added), len(paid_new), len(paid_updated)))
        return
    json.dump(wos + added, open(path, 'w'), indent=2, ensure_ascii=False)
    g = ['git', '-C', REPO]
    ident = ['-c', 'user.name=Big Brain Ape 🧠 👑', '-c', 'user.email=big.brain.ape.trading.bot@gmail.com']
    parts = []
    if added:
        parts.append('add ' + ', '.join(r['number'] for r in added))
    if paid_new:
        parts.append('paid ' + ', '.join(r['number'] for r in paid_new))
    if paid_updated:
        parts.append('mark paid ' + ', '.join(paid_updated))
    subprocess.run(g + ['add', 'work-orders.json'], check=True)
    subprocess.run(g + ident + ['commit', '-qm', 'Auto-update work orders %s: %s' % (
        datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).strftime('%Y-%m-%d %H:%M'), '; '.join(parts))], check=True)
    if push:
        subprocess.run(g + ident + ['pull', '-q', '--rebase'], check=True)
        subprocess.run(g + ['push', '-q'], check=True)
    print('ADDED: %d PAID_NEW: %d PAID_UPDATED: %d' % (len(added), len(paid_new), len(paid_updated)))


if __name__ == '__main__':
    main()
