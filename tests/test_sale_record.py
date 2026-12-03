"""Recording a sale: no Important dates, and the buyer is chosen, not created."""
import os, re, sys, tempfile
tmp = tempfile.mkdtemp()
os.environ['DATABASE_URL'] = f'sqlite:///{tmp}/test.db'
os.environ['EMAIL_SYNC_MINUTES'] = '0'
sys.path.insert(0, "/Users/samueljcowan/Documents/Documents - Samuel’s MacBook Air/GitHub/cr-property-db")
from datetime import date
from app import app, db, Property, Transaction, User, Organisation, Contact
app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
from werkzeug.security import generate_password_hash

with app.app_context():
    db.create_all()
    db.session.add(User(username='admin', password_hash=generate_password_hash('pw'), role='admin'))
    p = Property(address='1 High Street', postcode='TN1 1AA'); db.session.add(p); db.session.commit()
    sale = Transaction(property_id=p.id, transaction_type='Sale', reference='TR-0001',
                       status='Completed', completion_date=date(2026, 3, 1),
                       terms_agreed_date=date(2026, 1, 5))
    letting = Transaction(property_id=p.id, transaction_type='Letting', reference='TR-0002',
                          status='Terms Agreed')
    org = Organisation(name='Marsden Holdings')
    db.session.add_all([sale, letting, org]); db.session.commit()
    buyer = Contact(first_name='Jane', last_name='Buyer', email='jane@example.com',
                    phone='020 7000 0000', contact_type='Buyer', organisation_id=org.id)
    db.session.add(buyer); db.session.commit()
    SALE, LET, ORG = sale.id, letting.id, org.id

cl = app.test_client()
cl.post('/login', data={'username': 'admin', 'password': 'pw'}, follow_redirects=True)


def page(tid):
    r = cl.get(f'/transactions/{tid}')
    assert r.status_code == 200, r.status_code
    return r.get_data(as_text=True)


def picker(html, role):
    return html.split(f'data-role="{role}"')[1].split('class="orgpick-row"')[0]


# ── 1. A sale has no Important dates, and the boxes after it renumber ─────
h = page(SALE)
assert 'Important dates</div>' not in h, 'a sale still shows Important dates'
assert 'name="agreement_type"' not in h
assert '>8. Documents</div>' in h and '>9. Notes</div>' in h, 'sale boxes not renumbered'
print('1. a sale has no Important dates; Documents is 8, Notes is 9')

# ── 2. ...but its completion date is still there, in Solicitors ───────────
sol = h.split('7. Solicitors and progress</div>')[1].split('<!-- ──')[0]
assert 'name="completion_date"' in sol and 'value="2026-03-01"' in sol
assert h.count('name="completion_date"') == 1
print('2. the completion date moved to Solicitors and progress, value kept')

# ── 3. Saving a sale does not wipe the dates the page no longer shows ─────
cl.post(f'/transactions/{SALE}/save', data={'notes': 'x'}, follow_redirects=True)
with app.app_context():
    t = Transaction.query.get(SALE)
    assert t.terms_agreed_date == date(2026, 1, 5) and t.completion_date == date(2026, 3, 1)
    assert t.has_completed
print('3. saving a sale keeps its existing dates and it still counts as completed')

# ── 4. A letting is unchanged ─────────────────────────────────────────────
h = page(LET)
assert '>8. Important dates</div>' in h and 'name="agreement_type"' in h
assert '>9. Documents</div>' in h and '>10. Notes</div>' in h
assert h.count('name="completion_date"') == 1
assert 'Add new</button>' in picker(h, 'Tenant') and 'Add new</button>' in picker(h, 'Landlord')
print('4. a letting keeps Important dates, its numbering and Add new')

# ── 5. A sale's buyer cannot be created here; the seller still can ────────
h = page(SALE)
b = picker(h, 'Buyer')
assert 'Add new</button>' not in b and 'orgpick-create' not in b and 'orgpick-new' not in b
assert 'data-allow-new="0"' in b and '/contacts/new' in b
assert 'Add new</button>' in picker(h, 'Seller')
print('5. the buyer field on a sale is select-only and points to Contacts')

# ── 6. An existing buyer is found, linked, and their details pulled through
rows = cl.get('/api/organisations?q=Jane&role=Buyer').get_json()
assert [r['id'] for r in rows] == [ORG], rows
r = cl.post('/api/organisations/link', json={'organisation_id': ORG, 'role': 'Buyer',
                                            'transaction_id': SALE})
assert r.get_json().get('ok'), r.get_json()
b = picker(page(SALE), 'Buyer')
assert 'Marsden Holdings' in b and 'jane@example.com' in b and '020 7000 0000' in b
print('6. an existing buyer is selected and their contact details shown')

print('PASSED')
