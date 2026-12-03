"""Enquiries are linked to the exact unit, by the unit's existing reference."""
import os, sys, tempfile
from datetime import datetime

tmp = tempfile.mkdtemp()
os.environ['DATABASE_URL'] = f'sqlite:///{tmp}/test.db'
os.environ['EMAIL_SYNC_MINUTES'] = '0'
ROOT = "/Users/samueljcowan/Documents/Documents - Samuel’s MacBook Air/GitHub/cr-property-db"
sys.path.insert(0, ROOT)

import app as A
import portal_leads
import email_sync
from werkzeug.security import generate_password_hash

A.app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
db = A.db

with A.app.app_context():
    db.create_all()
    A._migrate_rates_tables()
    db.session.add(A.User(username='admin', role='admin', full_name='Benjamin Cowan',
                          password_hash=generate_password_hash('pw')))
    db.session.commit()

    # A building with two units to let, and a building with one unit.
    multi = A.Property(address='The Talina Centre, Bagleys Lane, London',
                       postcode='SW6 2BW', property_type='Industrial')
    single = A.Property(address='12 Kings Road, London', postcode='SW3 4RP',
                        property_type='Retail')
    db.session.add_all([multi, single]); db.session.commit()

    def unit(prop, name, unit_name, price, status='available'):
        p = A.Project(name=name, property_id=prop.id, fee_earner_id=1, status='Active',
                      instruction_type=A.INSTRUCTION_TO_LET,
                      project_ref=A.allocate_project_ref(A.INSTRUCTION_TO_LET))
        db.session.add(p); db.session.commit()
        l = A.Listing(project_id=p.id, property_id=prop.id, unit_name=unit_name,
                      listing_price=price, listing_price_unit='pa',
                      listing_status=status, set_as_to_let=True)
        db.session.add(l); db.session.commit()
        return p, l

    u11, l11 = unit(multi, 'Talina Centre', 'Unit 11', 18000)
    u30, l30 = unit(multi, 'Talina Centre', 'Unit 30', 24500, status='under-offer')
    u_one, l_one = unit(single, '12 Kings Road', 'Ground Floor', 30000)

    # Enquiries already on file before this change, with no unit.
    old_ref = A.Enquiry(subject=f'Zoopla — Bagleys Lane (ref CR-{l30.id})',
                        source='Zoopla', status='Open', property_id=multi.id)
    old_ambiguous = A.Enquiry(subject='Viewing request — Talina Centre, Bagleys Lane',
                              source='Website', status='Open', property_id=multi.id)
    old_single = A.Enquiry(subject='Viewing request — 12 Kings Road',
                           source='Website', status='Open', property_id=single.id)
    old_linked = A.Enquiry(subject=f'Mentions CR-{l30.id} but filed by hand',
                           source='Manual', status='Open', project_id=u11.id,
                           property_id=multi.id)
    general = A.Enquiry(subject='Looking for an office in Fulham', source='Manual',
                        status='Open')
    db.session.add_all([old_ref, old_ambiguous, old_single, old_linked, general])
    db.session.commit()

    IDS = dict(multi=multi.id, single=single.id, u11=u11.id, u30=u30.id, u_one=u_one.id,
               l11=l11.id, l30=l30.id, l_one=l_one.id,
               ref11=u11.project_ref, ref30=u30.project_ref, ref_one=u_one.project_ref,
               old_ref=old_ref.id, old_ambiguous=old_ambiguous.id,
               old_single=old_single.id, old_linked=old_linked.id, general=general.id)

cl = A.app.test_client()
cl.post('/login', data={'username': 'admin', 'password': 'pw'}, follow_redirects=True)


def enquiry(eid):
    with A.app.app_context():
        e = A.Enquiry.query.get(eid)
        return dict(project_id=e.project_id, property_id=e.property_id,
                    received=e.property_ref_received, unmatched=e.unit_unmatched)


# ── 1. Every existing form of a unit's reference resolves to the same unit ─
with A.app.app_context():
    for text in (IDS['ref30'], IDS['ref30'].lower(), f"CR-{IDS['l30']}",
                 f"cr-lst-{IDS['l30']}", f"Re: enquiry (ref CR-{IDS['l30']})"):
        proj, _ = A.resolve_unit_reference(text)
        assert proj is not None and proj.id == IDS['u30'], text
    assert A.resolve_unit_reference('CR-99999')[0] is None
    assert A.resolve_unit_reference('no reference here')[0] is None
    # Nothing new is created: the unit count is what it was.
    assert A.Project.query.count() == 3 and A.Listing.query.count() == 3
print('1. CR-L…, CR-<n> and cr-lst-<n> all resolve to the same unit; nothing new created')


# ── 2. The existing enquiries are placed by the one-off backfill ───────────
with A.app.app_context():
    A._migrate_enquiry_units()
assert enquiry(IDS['old_ref'])['project_id'] == IDS['u30'], 'the reference was not used'
amb = enquiry(IDS['old_ambiguous'])
assert amb['project_id'] is None and amb['unmatched'], 'a two-unit building was guessed'
assert amb['received'] == 'Talina Centre, Bagleys Lane', amb['received']
assert enquiry(IDS['old_single'])['project_id'] == IDS['u_one'], 'a one-unit building was not linked'
assert enquiry(IDS['old_linked'])['project_id'] == IDS['u11'], 'a hand-filed enquiry was changed'
assert not enquiry(IDS['general'])['unmatched'], 'a general requirement was flagged'
with A.app.app_context():
    A.Enquiry.query.get(IDS['old_single']).project_id = None
    db.session.commit()
    A._migrate_enquiry_units()          # marker set: must not run again
assert enquiry(IDS['old_single'])['project_id'] is None, 'the backfill ran twice'
print('2. existing enquiries: matched by reference or a one-unit building, '
      'ambiguous ones flagged, hand-filed ones untouched, runs once')


# ── 3. A website enquiry with the unit's id goes to that exact unit ────────
def web(**extra):
    data = {'from_name': 'Web Visitor', 'from_email': f'v{len(extra)}{id(extra)}@example.com',
            'message': 'Can I view it?', 'interest': 'Arrange a viewing',
            'property': 'Talina Centre — The Talina Centre, Bagleys Lane, SW6 2BW',
            'transaction': 'let'}
    data.update(extra)
    r = cl.post('/api/enquiry', json=data)
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()['enquiry_id']

e1 = web(ref=f"cr-lst-{IDS['l30']}")
got = enquiry(e1)
assert got['project_id'] == IDS['u30'] and got['property_id'] == IDS['multi'], got
assert got['received'] == f"cr-lst-{IDS['l30']}"
print('3. website enquiry with cr-lst-<n> is linked to that unit, not its neighbour')

# ── 4. The listing page's contact link (?property=cr-lst-<n>) also works ───
e2 = web(property=f"cr-lst-{IDS['l11']}", from_email='contact-page@example.com')
assert enquiry(e2)['project_id'] == IDS['u11']
print('4. the contact form carrying cr-lst-<n> as the property is matched too')

# ── 5. An address only, on a two-unit building, is flagged not guessed ────
e3 = web(from_email='address-only@example.com')
got = enquiry(e3)
assert got['project_id'] is None and got['property_id'] == IDS['multi'] and got['unmatched'], got
e4 = web(from_email='single@example.com',
         property='12 Kings Road — 12 Kings Road, London, SW3 4RP')
assert enquiry(e4)['project_id'] == IDS['u_one'], 'a one-unit building was not matched'
print('5. address only: one-unit building matched, two-unit building flagged')


# ── 6. A portal lead's CR-<n> reaches the exact unit ───────────────────────
BODY = f"""You have received a new enquiry from Zoopla.
Property: Unit 30, The Talina Centre, Bagleys Lane, London SW6 2BW
Reference: CR-{IDS['l30']}
Name: Pat Lee
Email: pat.lee@example.com
Telephone: 07700 900555
Message:
Please send details.
"""
with A.app.app_context():
    parsed = portal_leads.parse_lead('New enquiry', BODY, 'noreply@zoopla.co.uk')
    z = email_sync._ingest_portal_lead(db, A.Contact, A.Enquiry, A.EnquiryNote,
                                       parsed, 'New enquiry', BODY, 'z-units-1',
                                       datetime.utcnow())
    db.session.commit()
    zid = z.id
got = enquiry(zid)
assert got['project_id'] == IDS['u30'] and got['received'] == f"CR-{IDS['l30']}", got
BODY2 = BODY.replace(f"Reference: CR-{IDS['l30']}\n", '').replace('Unit 30, ', '')
with A.app.app_context():
    parsed = portal_leads.parse_lead('New enquiry', BODY2, 'noreply@zoopla.co.uk')
    z2 = email_sync._ingest_portal_lead(db, A.Contact, A.Enquiry, A.EnquiryNote,
                                        parsed, 'New enquiry', BODY2, 'z-units-2',
                                        datetime.utcnow())
    db.session.commit()
    z2id = z2.id
assert enquiry(z2id)['project_id'] is None and enquiry(z2id)['unmatched']
print('6. Zoopla lead with CR-<n> linked to the unit; without it, flagged')


# ── 7. The enquiry page shows the unit, with the unit's own reference ──────
page = cl.get(f'/enquiries/{e1}').get_data(as_text=True)
box = page.split('id="unit-box"')[1].split('<!-- ── Contact details')[0]
for want in ('Talina Centre', 'Unit 30', 'The Talina Centre, Bagleys Lane, London, SW6 2BW',
             IDS['ref30'], '£24,500 per annum', 'Under Offer',
             f'/projects/{IDS["u30"]}#tab-listing'):
    assert want in box, f'{want!r} missing from the unit box'
assert 'Unit 11' not in box
print('7. the enquiry shows property, unit, address, the unit\'s own reference, '
      'asking rent and availability, linked to the unit record')


# ── 8. An unmatched enquiry is flagged and can be assigned by hand ─────────
page = cl.get(f'/enquiries/{e3}').get_data(as_text=True)
box = page.split('id="unit-box"')[1].split('<!-- ── Contact details')[0]
assert 'Not matched to a unit' in box and 'name="project_id" form="unit-form"' in box
r = cl.post(f'/enquiries/{e3}/assign-unit', data={'project_id': IDS['u11']})
assert r.status_code == 302
got = enquiry(e3)
assert got['project_id'] == IDS['u11'] and got['property_id'] == IDS['multi'] and not got['unmatched']
print('8. an unmatched enquiry is flagged, assigned by hand, and its property follows')


# ── 9. Each unit's record shows its own enquiries, not its neighbour's ─────
p30 = cl.get(f'/projects/{IDS["u30"]}').get_data(as_text=True)
p11 = cl.get(f'/projects/{IDS["u11"]}').get_data(as_text=True)
assert f'/enquiries/{e1}"' in p30 and f'/enquiries/{e1}"' not in p11, \
    "unit 30's enquiry shows on unit 11"
assert f'/enquiries/{e2}"' in p11 and f'/enquiries/{e2}"' not in p30
assert f'/enquiries/{zid}"' in p30
print('9. a unit record lists its own enquiries only')


# ── 10. The register flags unmatched ones and finds enquiries by reference ─
lst = cl.get('/enquiries?unit=unmatched').get_data(as_text=True)
assert f'/enquiries/{z2id}"' in lst and f'/enquiries/{e1}"' not in lst
found = cl.get(f'/enquiries?q={IDS["ref30"]}').get_data(as_text=True)
assert f'/enquiries/{e1}"' in found and f'/enquiries/{e2}"' not in found
print('10. the register filters unmatched enquiries and searches by unit reference')

print('PASSED')
