import io
import os
import re
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, abort
from flask_sqlalchemy import SQLAlchemy
from flask_cors import CORS
from flask_login import LoginManager, UserMixin, login_user, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
import ms_graph
import ms_sync
from datetime import datetime, date, timedelta

app = Flask(__name__)
# Use DATABASE_URL from environment (Railway/Postgres) or fall back to local SQLite
_db_url = os.environ.get('DATABASE_URL', 'sqlite:///property.db')
# Railway gives postgres:// but SQLAlchemy needs postgresql://
if _db_url.startswith('postgres://'):
    _db_url = _db_url.replace('postgres://', 'postgresql://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = _db_url

# Session signing key. There is deliberately no hard-coded fallback: this
# repository is public, so a known key would let anyone forge an admin session
# cookie and read the whole client database without a password. Without
# SECRET_KEY set, a random one is generated per boot — safe, but everyone is
# signed out on each deploy, which is the nudge to set the variable.
_secret = os.environ.get('SECRET_KEY')
if not _secret:
    import secrets as _secrets
    _secret = _secrets.token_hex(32)
    print('WARNING: SECRET_KEY is not set. Using a random key — logins will be '
          'dropped on every restart. Set SECRET_KEY in the Railway variables.')
app.config['SECRET_KEY'] = _secret

# Cookies carry access to client personal data: keep them off JavaScript, off
# plain HTTP, and out of cross-site requests.
_local = _db_url.startswith('sqlite')
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=not _local,
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SAMESITE='Lax',
    REMEMBER_COOKIE_SECURE=not _local,
    REMEMBER_COOKIE_DURATION=timedelta(days=14),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=30 * 1024 * 1024,      # 30 MB cap on any upload
)

db = SQLAlchemy(app)

# The public API is only ever called by the website. Anything else has no
# business reading it from a browser.
CORS(app, resources={r'/api/*': {'origins': [
    'https://cowanandrutter.com',
    'https://www.cowanandrutter.com',
    'https://samuelcowan-glitch.github.io',
]}})

login_manager = LoginManager(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Please log in to access the database.'
login_manager.login_message_category = 'warning'

DEFAULT_PASSWORD = 'changeme'


# ── Cross-site request forgery ───────────────────────────────────────────────
# Every state-changing request must carry a token tied to the session. Without
# this, a page on another site could make your browser POST to the CRM using
# your logged-in session — deleting records or changing data silently.

CSRF_FIELD = '_csrf'
CSRF_EXEMPT = {'api_enquiry'}          # public website endpoint, rate-limited instead


def csrf_token():
    """The token for this session, created on first use."""
    import secrets as _s
    if CSRF_FIELD not in session:
        session[CSRF_FIELD] = _s.token_urlsafe(32)
    return session[CSRF_FIELD]


app.jinja_env.globals['csrf_token'] = csrf_token
app.jinja_env.globals['timedelta'] = timedelta


@app.before_request
def _csrf_protect():
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return
    if request.endpoint in CSRF_EXEMPT:
        return
    # app.config['TESTING'] can only be set inside the process, never by a
    # request, so this cannot be used to get around the check in production.
    if app.config.get('TESTING'):
        return
    import hmac
    sent = (request.form.get(CSRF_FIELD)
            or request.headers.get('X-CSRF-Token')
            or (request.get_json(silent=True) or {}).get(CSRF_FIELD) or '')
    expected = session.get(CSRF_FIELD, '')
    if not expected or not hmac.compare_digest(str(sent), str(expected)):
        app.logger.warning('CSRF check failed for %s from %s', request.endpoint, _login_key())
        abort(400, description='Your session expired or the form was not submitted from this site. '
                               'Please reload the page and try again.')


_FORM_TAG = re.compile(r'<form\b[^>]*>', re.I)


@app.after_request
def _csrf_inject(resp):
    """Put the token in every form and in a meta tag, on the way out.

    Doing it here rather than in each template means no form can be added later
    without protection, and nothing needs a token pasted into it by hand.
    """
    ctype = (resp.headers.get('Content-Type') or '')
    if not ctype.startswith('text/html') or resp.direct_passthrough:
        return resp
    try:
        html_body = resp.get_data(as_text=True)
    except (UnicodeDecodeError, RuntimeError):
        return resp
    if '<form' not in html_body and '</head>' not in html_body:
        return resp

    token = csrf_token()
    field = f'<input type="hidden" name="{CSRF_FIELD}" value="{token}">'

    def add(match):
        tag = match.group(0)
        if re.search(r'method\s*=\s*["\']?post', tag, re.I) is None:
            return tag                      # GET forms need no token
        return tag + field

    html_body = _FORM_TAG.sub(add, html_body)
    # so fetch() calls can send the token as a header
    html_body = html_body.replace('</head>',
        f'<meta name="csrf-token" content="{token}"></head>', 1)
    resp.set_data(html_body)
    return resp


@app.after_request
def _security_headers(resp):
    """Standard hardening headers.

    nosniff matters most here: uploaded files are served back from this origin,
    so a file that claims to be an image but contains HTML must never be
    rendered as a page.
    """
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    resp.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    resp.headers.setdefault('Permissions-Policy', 'geolocation=(), microphone=(), camera=()')
    # The CRM serves its own scripts and styles. 'unsafe-inline' is still needed
    # for the inline handlers and style attributes throughout the templates;
    # removing those is the next step to a stricter policy.
    resp.headers.setdefault('Content-Security-Policy',
        "default-src 'self'; "
        "img-src 'self' data: https://web-production-3d01.up.railway.app https://images.unsplash.com; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "connect-src 'self'; frame-ancestors 'self'; base-uri 'self'; form-action 'self'")
    if not _local:
        resp.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
    return resp


# ── Login throttling ─────────────────────────────────────────────────────────
# Small in-memory counter — enough to stop password guessing against a single
# admin account on a single web process. A managed WAF would do this properly.
_LOGIN_FAILURES = {}
LOGIN_MAX_ATTEMPTS = 8
LOGIN_LOCKOUT_MINUTES = 15


def _login_key():
    fwd = (request.headers.get('X-Forwarded-For') or '').split(',')[0].strip()
    return fwd or request.remote_addr or 'unknown'


def _login_blocked():
    rec = _LOGIN_FAILURES.get(_login_key())
    if not rec:
        return 0
    count, until = rec
    if count >= LOGIN_MAX_ATTEMPTS and until > datetime.utcnow():
        return int((until - datetime.utcnow()).total_seconds() // 60) + 1
    return 0


def _login_failed():
    key = _login_key()
    count = _LOGIN_FAILURES.get(key, (0, None))[0] + 1
    _LOGIN_FAILURES[key] = (count, datetime.utcnow() + timedelta(minutes=LOGIN_LOCKOUT_MINUTES))


def _login_succeeded():
    _LOGIN_FAILURES.pop(_login_key(), None)


# ── Models ─────────────────────────────────────────────────────────────────

class Council(db.Model):
    """A billing authority, and how to reach its business rates team.

    Held once, centrally, rather than typed onto each property or written into
    a brochure template. When a council changes its number, it is corrected
    here and every property and every set of particulars follows.
    """
    __tablename__ = 'councils'
    id           = db.Column(db.Integer, primary_key=True)
    name         = db.Column(db.String(160), nullable=False, unique=True)
    short_name   = db.Column(db.String(80))       # for a list, where the full name is long
    phone        = db.Column(db.String(40))
    email        = db.Column(db.String(160))
    website      = db.Column(db.String(255))
    address      = db.Column(db.Text)
    verified_on  = db.Column(db.Date)             # when the office last checked these
    active       = db.Column(db.Boolean, default=True, nullable=False)
    notes        = db.Column(db.Text)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)

    properties = db.relationship('Property', backref='council', lazy=True)

    @property
    def label(self):
        return self.short_name or self.name

    @property
    def contact_line(self):
        """The council's number, for a brochure. Nothing else goes on one."""
        return (self.phone or '').strip()

    def __repr__(self):
        return f'<Council {self.name}>'


class RatesMultiplier(db.Model):
    """A published multiplier, for one tax year.

    Effective-dated rather than written into the code, because the government
    sets a new one every year and changes who may use which. Adding next
    year's figures is a row, not a release.
    """
    __tablename__ = 'rates_multipliers'
    id           = db.Column(db.Integer, primary_key=True)
    tax_year     = db.Column(db.String(10), nullable=False, index=True)   # 2025/26
    name         = db.Column(db.String(120), nullable=False)             # Standard multiplier
    multiplier_type = db.Column(db.String(40))                           # Standard / Small business
    value        = db.Column(db.Integer, nullable=False)                 # scaled: 0.499 -> 49900
    category     = db.Column(db.String(60))       # a property category, or blank for any
    rv_min       = db.Column(db.BigInteger)       # pence, inclusive; blank for no floor
    rv_max       = db.Column(db.BigInteger)       # pence, exclusive; blank for no ceiling
    starts_on    = db.Column(db.Date)
    ends_on      = db.Column(db.Date)
    source       = db.Column(db.String(255))      # where the figure came from
    verified_on  = db.Column(db.Date)             # when the office last checked it
    active       = db.Column(db.Boolean, default=True, nullable=False)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def display_value(self):
        import business_rates as br
        return br.multiplier_str(self.value)

    @property
    def is_verified(self):
        return self.verified_on is not None

    def as_row(self):
        """The plain dictionary the calculation module works in."""
        return {'id': self.id, 'tax_year': self.tax_year, 'name': self.name,
                'multiplier_type': self.multiplier_type, 'value': self.value,
                'category': self.category, 'rv_min': self.rv_min,
                'rv_max': self.rv_max, 'starts_on': self.starts_on,
                'source': self.source, 'verified_on': self.verified_on}

    def __repr__(self):
        return f'<RatesMultiplier {self.tax_year} {self.name}>'


class RatesCalculation(db.Model):
    """One saved estimate, with every input that produced it.

    Kept rather than overwritten. A brochure issued last year quoted a figure,
    and the record of how that figure was reached has to survive the next tax
    year's recalculation. Only one row per property is current; the rest are
    history and are never edited.
    """
    __tablename__ = 'rates_calculations'
    id            = db.Column(db.Integer, primary_key=True)
    property_id   = db.Column(db.Integer, db.ForeignKey('properties.id'),
                              nullable=False, index=True)
    is_current    = db.Column(db.Boolean, default=True, nullable=False, index=True)

    tax_year      = db.Column(db.String(10), nullable=False)
    rateable_value = db.Column(db.BigInteger)     # pence

    multiplier_id    = db.Column(db.Integer, db.ForeignKey('rates_multipliers.id'))
    multiplier_value = db.Column(db.Integer)      # scaled, as used
    multiplier_name  = db.Column(db.String(120))  # as it read at the time
    multiplier_type  = db.Column(db.String(40))
    multiplier_overridden = db.Column(db.Boolean, default=False, nullable=False)
    override_reason  = db.Column(db.Text)

    base_payable  = db.Column(db.BigInteger)      # pence
    relief_type   = db.Column(db.String(80))
    relief_percent = db.Column(db.Numeric(6, 3))
    relief_amount = db.Column(db.BigInteger)      # pence
    # Which of the two the figure above came from, and the declaration that
    # allowed the automatic one. Kept with the estimate because "why is there
    # 50% relief on this?" has to be answerable a year later.
    relief_source = db.Column(db.String(20))      # 'automatic' | 'manual' | None
    sbrr_declared = db.Column(db.Boolean, default=False)
    transitional  = db.Column(db.BigInteger)      # pence, may be negative
    supplement    = db.Column(db.BigInteger)      # pence
    supplement_label = db.Column(db.String(120))
    other_adjustment = db.Column(db.BigInteger)   # pence, may be negative
    estimated_payable = db.Column(db.BigInteger)  # pence

    notes         = db.Column(db.Text)            # internal; never on a brochure
    calculated_on = db.Column(db.Date)
    calculated_by = db.Column(db.String(80))
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)

    multiplier = db.relationship('RatesMultiplier', lazy=True)

    @property
    def estimated(self):
        import business_rates as br
        return br.money(self.estimated_payable)

    @property
    def monthly_payable(self):
        from decimal import Decimal, ROUND_HALF_UP
        if self.estimated_payable is None:
            return None
        return int((Decimal(self.estimated_payable) / 12)
                   .quantize(Decimal('1'), rounding=ROUND_HALF_UP))

    def __repr__(self):
        return f'<RatesCalculation property={self.property_id} {self.tax_year}>'


class Property(db.Model):
    __tablename__ = 'properties'
    id = db.Column(db.Integer, primary_key=True)
    address = db.Column(db.String(255), nullable=False)
    postcode = db.Column(db.String(20), nullable=False)
    property_type = db.Column(db.String(50))          # Office, Retail, Industrial, etc.
    size = db.Column(db.Float)
    measurement_type = db.Column(db.String(10))        # GIA, NIA, GEA
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # ── Residential use type ──
    residential_use   = db.Column(db.String(30))  # Owner Occupied, HMO, Residential Investment, Vacant

    # ── Website listing fields ──
    website_listed    = db.Column(db.Boolean, default=False)
    website_category  = db.Column(db.String(20))   # commercial / residential
    listing_status    = db.Column(db.String(20))   # available / under-offer / let-agreed / sold
    featured          = db.Column(db.Boolean, default=False)
    area              = db.Column(db.String(100))  # e.g. Chelsea, Fulham
    use_class         = db.Column(db.String(30))   # office / retail / industrial (commercial)
    listing_price     = db.Column(db.Float)
    listing_price_unit= db.Column(db.String(10))   # pa / pcm / sale / poa
    price_display     = db.Column(db.String(100))  # optional custom price string
    beds              = db.Column(db.Integer)
    baths             = db.Column(db.Integer)
    lat               = db.Column(db.Float)
    lng               = db.Column(db.Float)
    photo_id          = db.Column(db.String(100))
    blurb             = db.Column(db.Text)
    listing_size      = db.Column(db.Float)
    listing_size_unit = db.Column(db.String(20))
    # ── Attachments ──
    brochure_data     = db.deferred(db.Column(db.LargeBinary))
    brochure_filename = db.Column(db.String(255))
    brochure_size     = db.Column(db.Integer)
    floor_plan_data   = db.deferred(db.Column(db.LargeBinary))
    floor_plan_filename = db.Column(db.String(255))
    floor_plan_size   = db.Column(db.Integer)

    # ── Business rates ──
    # The billing authority is a fact about the property, so it is held here
    # and every instruction on the property inherits it.
    council_id        = db.Column(db.Integer, db.ForeignKey('councils.id'), index=True)

    # A council's own figure, kept apart from anything the CRM worked out. One
    # is evidence; the other is an estimate, and a brochure must not blur them.
    rates_confirmed        = db.Column(db.Boolean, default=False)
    rates_confirmed_amount = db.Column(db.BigInteger)     # pence
    rates_confirmed_on     = db.Column(db.Date)
    rates_confirmed_ref    = db.Column(db.Text)
    rates_confirmed_by     = db.Column(db.String(80))

    rates_calculations = db.relationship(
        'RatesCalculation', backref='prop', lazy=True,
        cascade='all, delete-orphan',
        order_by='RatesCalculation.created_at.desc()')

    # Who the property is held for. Their details are read from their own
    # record and never copied here.
    client_contact_id = db.Column(db.Integer, db.ForeignKey('contacts.id'), index=True)

    transactions = db.relationship('Transaction', backref='property', lazy=True, cascade='all, delete-orphan')
    projects = db.relationship('Project', backref='property', lazy=True, cascade='all, delete-orphan')

    @property
    def tenures(self):
        return [t for t in self.transactions if t.is_letting]

    @property
    def client_contact(self):
        return Contact.query.get(self.client_contact_id) if self.client_contact_id else None

    @property
    def display_size(self):
        """The floor area, with the basis it was measured on where that is
        known. A size recorded without a basis used to show as nothing at all,
        so a property whose area the office knew perfectly well appeared to
        have none — on its own page, on its instruction and on its
        transactions. The basis is worth saying; not knowing it is not a
        reason to withhold the figure."""
        if not self.size:
            return '—'
        if self.measurement_type:
            return f"{self.size:,.0f} sq ft ({self.measurement_type})"
        return f"{self.size:,.0f} sq ft"

    # ── Business rates ──

    @property
    def current_rates(self):
        """The saved estimate in force, or nothing. History is not returned."""
        return next((c for c in self.rates_calculations if c.is_current), None)

    @property
    def rateable_value(self):
        """The rateable value the current estimate was worked from, in pence."""
        current = self.current_rates
        return current.rateable_value if current else None

    @property
    def listing_rateable_value(self):
        """A rateable value typed on one of this property's listings, in pence.

        That field predates the calculator. It is not used for anything on a
        brochure any more, but somebody may have typed a figure into it, so the
        calculator offers it rather than letting the two quietly disagree.
        """
        row = (Listing.query
               .filter(Listing.property_id == self.id,
                       Listing.rateable_value.isnot(None),
                       Listing.rateable_value > 0)
               .order_by(Listing.id.desc()).first())
        if not row:
            return None
        import business_rates as _br
        return _br.to_pence(row.rateable_value)

    @property
    def rates_for_brochure(self):
        """What a brochure may quote, in pence, or None.

        The CRM's own estimate, and nothing else. Older records may still hold
        a council-confirmed figure from when the CRM asked for one; it is not
        read here and cannot override the estimate. The columns are left in
        place rather than dropped, so no history is destroyed.
        """
        current = self.current_rates
        if current and current.estimated_payable is not None:
            return current.estimated_payable
        return None


# ── Property types ───────────────────────────────────────────────────────────
#
# One list, used wherever a property type is offered, so the same words mean
# the same thing on a property, an instruction, an applicant's requirements and
# a website listing. The value stored is the label: it reads properly in older
# records and in exports, and there is only one of it.
#
# Light Industrial is its own category, never rolled in with Industrial. A
# workshop is not a warehouse, and an applicant who asked for one has not asked
# for the other.

PROPERTY_TYPES = [
    'Office',
    'Retail',
    'Industrial',
    'Creative / Art Studio',
    'Light Industrial',
]

# Kept so records entered before this list are still offered their own value
# and are never silently rewritten.
PROPERTY_TYPES_LEGACY = [
    'Warehouse', 'Residential', 'Mixed Use', 'Land', 'Hotel', 'Leisure', 'Other',
]

ALL_PROPERTY_TYPES = PROPERTY_TYPES + PROPERTY_TYPES_LEGACY


def property_type_options(current=None):
    """The types to offer, with anything already on the record kept.

    A property recorded years ago as something no longer offered keeps its own
    value rather than being quietly changed to the nearest thing.
    """
    options = list(ALL_PROPERTY_TYPES)
    if current and current not in options:
        options.append(current)
    return options


def same_property_type(wanted, found):
    """Whether a property's type is the one asked for.

    Compared whole, not by substring. "Industrial" and "Light Industrial"
    share a word and are different things; matching on the word alone would
    offer every warehouse to somebody who asked for a workshop.
    """
    return (wanted or '').strip().lower() == (found or '').strip().lower()


# ── Transactions: the shared vocabulary and the money rules ──────────────────

# What kind of deal a transaction is, in the words the office uses. It used to
# be stored as "Capital" and "Leasehold", which are the words for a tenure, not
# for a deal — a letting of a long leasehold is still a letting. Older records
# are rewritten to these on the next boot; both are read either way in the
# meantime so nothing is stranded.
TRANSACTION_KINDS = ['Letting', 'Sale']
LEGACY_KINDS = {'Capital': 'Sale', 'Leasehold': 'Letting'}
SALE_KINDS = ('Sale', 'Capital')


def transaction_kind(value):
    """The deal kind, whichever word a record happens to carry."""
    value = (value or '').strip()
    return LEGACY_KINDS.get(value, value)


TRANSACTION_STATUSES = [
    'Draft', 'In Progress', 'Under Offer', 'Terms Agreed',
    'Solicitors Instructed', 'Completed', 'Commission Billed', 'Part Paid',
    'Paid', 'Fallen Through', 'Archived',
]

# How far a transaction has actually got. The single status field mixes
# progression with payment — "Paid" says nothing about whether it completed —
# so the two are read apart. A transaction that has been billed or paid must
# have completed to get there, so its stage is Completed.
TRANSACTION_STAGES = [
    'Draft', 'In Progress', 'Under Offer', 'Terms Agreed',
    'Solicitors Instructed', 'Completed',
]

STATUS_TO_STAGE = {
    'Commission Billed': 'Completed',
    'Part Paid': 'Completed',
    'Paid': 'Completed',
}

# Where the money has got to. Worked out from what is actually recorded
# against the transaction, never from its stage: completing a deal does not
# pay the invoice.
PAYMENT_STATES = ['Not Billed', 'Commission Billed', 'Part Paid', 'Paid']

# Earned nothing, so left out of every figure on the dashboard.
TRANSACTION_EXCLUDED = {'Fallen Through', 'Archived'}

# Reached completion. A transaction does not stop being completed once the
# invoice is raised or paid, so those statuses count too.
TRANSACTION_COMPLETED = {'Completed', 'Commission Billed', 'Part Paid', 'Paid'}

# Pipeline weight for the new stage, between agreed and with the solicitors.


# A letting goes through solicitors; a licence does not, so the solicitor
# details are put away when one is chosen.
AGREEMENT_TYPES = ['Letting', 'Licence']

# The VAT rate used when a transaction does not carry its own.
VAT_RATE_DEFAULT = float(os.environ.get('VAT_RATE', '20'))


def money_gbp(amount, blank='—'):
    """A sum of money the way an invoice writes it: £12,345.00."""
    if amount is None:
        return blank
    return f'£{float(amount):,.2f}'


def _listing_service_charge(listing):
    """The service charge on a listing, in words, or None where there is none.

    Written once and read by both the brochure and the website, so the two
    cannot phrase the same figure differently. A comment typed by hand wins,
    because somebody has said it better than a number can; otherwise it is
    "Included" where the charge is marked not applicable, or the figure per
    square foot.
    """
    if listing is None:
        return None
    comment = (getattr(listing, 'service_charge_comment', None) or '').strip()
    if comment:
        return comment
    if getattr(listing, 'service_charge_na', False):
        return 'Included'
    charge = getattr(listing, 'service_charge', None)
    return f'{money_gbp(charge)} per sq ft' if charge else None


def money_short(amount):
    """A sum for a chart axis, where the pennies would only be noise."""
    if amount is None:
        return '—'
    a = float(amount)
    if abs(a) >= 1_000_000:
        return f'£{a / 1_000_000:,.2f}m'.replace('.00m', 'm')
    if abs(a) >= 1_000:
        return f'£{a / 1_000:,.1f}k'.replace('.0k', 'k')
    return f'£{a:,.0f}'


class Transaction(db.Model):
    __tablename__ = 'transactions'
    id = db.Column(db.Integer, primary_key=True)
    property_id = db.Column(db.Integer, db.ForeignKey('properties.id'), nullable=False)
    transaction_type = db.Column(db.String(20), nullable=False)   # Capital, Leasehold
    tenure_type = db.Column(db.String(30))                         # Freehold, Leasehold, Sub-lease
    transaction_date = db.Column(db.Date)
    value = db.Column(db.Float)
    vendor = db.Column(db.String(255))
    purchaser = db.Column(db.String(255))
    landlord = db.Column(db.String(255))
    tenant = db.Column(db.String(255))
    lease_start = db.Column(db.Date)
    lease_end = db.Column(db.Date)
    rent_pa = db.Column(db.Float)
    break_clause = db.Column(db.String(100))
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # ── Who handled the transaction ──
    done_by           = db.Column(db.String(20))    # CR / Third Party
    third_party_name  = db.Column(db.String(255))   # name if third party

    # ── Leasehold detail fields ──
    part_or_floor     = db.Column(db.String(100))
    source            = db.Column(db.String(50))    # Agent / Direct / Auction etc.
    source_contact    = db.Column(db.String(255))
    nda               = db.Column(db.Boolean, default=False)
    size_units        = db.Column(db.String(20))    # sq ft / sq m / acres
    size_basis        = db.Column(db.String(20))    # GIA / NIA / GEA / IPMS
    demise_description= db.Column(db.Text)
    incentive_years   = db.Column(db.Float)         # rent-free period (years)
    headline_rate     = db.Column(db.Float)         # headline rent £
    headline_rate_unit= db.Column(db.String(10))    # pa / pcm / psf
    net_rate          = db.Column(db.Float)         # net effective rent £
    next_break_date   = db.Column(db.Date)
    no_break          = db.Column(db.Boolean, default=False)
    next_review_date  = db.Column(db.Date)
    no_review         = db.Column(db.Boolean, default=False)
    review_type       = db.Column(db.String(30))    # Open Market / RPI / Fixed / Stepped
    repair            = db.Column(db.String(20))    # FRI / IRI / Internal
    alienation        = db.Column(db.String(50))
    primary_use_class = db.Column(db.String(20))    # E / B2 / B8 / C1 etc.
    lt_act            = db.Column(db.String(30))    # Inside / Outside 1954 Act
    epc_rating        = db.Column(db.String(5))     # A-G
    fitted            = db.Column(db.String(20))    # Shell & Core / Cat A / Cat A+ / Cat B

    # ── Capital analysis fields ──
    description       = db.Column(db.Text)         # property description (for comps)
    niy               = db.Column(db.Float)         # Net Initial Yield %  (commercial)
    giy               = db.Column(db.Float)         # Gross Initial Yield % (residential investment)
    capital_rate_psf  = db.Column(db.Float)         # £ per sq ft
    wault             = db.Column(db.Float)         # Weighted Avg Unexpired Lease Term (years)
    passing_income    = db.Column(db.Float)         # £ pa
    income_pct        = db.Column(db.Float)         # % income producing
    erv               = db.Column(db.Float)         # Estimated Rental Value £ pa
    tenant_covenant   = db.Column(db.String(50))    # Strong / Satisfactory / Weak
    written_analysis  = db.Column(db.Text)          # free-text analysis

    # ── Fee and invoicing ──
    # These carry the money. Nothing here is derived and stored: the
    # commission, VAT, invoice total and outstanding balance are all worked
    # out from these on the way out, so a figure can never go stale.
    # ── Progressing the deal ──
    # A sale or letting between terms agreed and completion is a chasing job.
    # The solicitors are already recorded below; what was missing is when to
    # chase next, and what completion is being aimed at.
    next_call         = db.Column(db.Date, index=True)
    next_call_note    = db.Column(db.String(255))
    target_completion = db.Column(db.Date)

    reference         = db.Column(db.String(30), unique=True, index=True)  # TR-0001
    status            = db.Column(db.String(30), default='Draft', index=True)
    fee_earner        = db.Column(db.String(120), index=True)   # kept: what was typed before
    fee_earner_id     = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    client            = db.Column(db.String(255))   # who we act for and invoice
    project_id        = db.Column(db.Integer, db.ForeignKey('projects.id'))
    agreed_value      = db.Column(db.Float)         # agreed rent or sale price
    fee_type          = db.Column(db.String(20))    # Percentage / Fixed
    fee_percent       = db.Column(db.Float)         # % of the agreed value
    fixed_fee         = db.Column(db.Float)         # £, used instead of a %
    vat_rate          = db.Column(db.Float)         # % — blank means the default
    # What was actually invoiced, net of VAT. The fee is normally worked
    # out from the rate and the deal value, but an invoice can be raised
    # for a figure that is neither -- a part bill, a negotiated sum, a
    # fee agreed outside the rate. Recorded here it is still billed
    # commission, and the figures say so.
    commission_invoiced = db.Column(db.Float)
    invoice_number    = db.Column(db.String(40))
    invoice_date      = db.Column(db.Date, index=True)
    payment_due_date  = db.Column(db.Date)
    completion_date   = db.Column(db.Date, index=True)
    agreement_type    = db.Column(db.String(20))    # Licence / Letting
    expected_completion_date = db.Column(db.Date, index=True)
    terms_agreed_date         = db.Column(db.Date)
    solicitors_instructed_date = db.Column(db.Date)

    # ── Solicitors ──
    # The solicitors as contacts on record. The free-text names below are
    # kept for anything typed before there was anybody to point at, and
    # for a solicitor nobody wants filed.
    client_solicitor_contact_id = db.Column(
        db.Integer, db.ForeignKey('contacts.id'), index=True)
    other_solicitor_contact_id = db.Column(
        db.Integer, db.ForeignKey('contacts.id'), index=True)
    client_solicitor       = db.Column(db.String(255))
    client_solicitor_firm  = db.Column(db.String(255))
    client_solicitor_email = db.Column(db.String(255))
    client_solicitor_phone = db.Column(db.String(60))
    other_solicitor        = db.Column(db.String(255))
    other_solicitor_firm   = db.Column(db.String(255))
    other_solicitor_email  = db.Column(db.String(255))
    other_solicitor_phone  = db.Column(db.String(60))

    organisation_links = db.relationship(
        'OrganisationRole', lazy=True,
        primaryjoin='Transaction.id == foreign(OrganisationRole.transaction_id)',
        viewonly=True)
    payments  = db.relationship('TransactionPayment', backref='transaction',
                                lazy=True, cascade='all, delete-orphan')
    documents = db.relationship('TransactionDocument', backref='transaction',
                                lazy=True, cascade='all, delete-orphan')
    project   = db.relationship('Project', foreign_keys=[project_id])
    client_solicitor_contact = db.relationship(
        'Contact', foreign_keys=[client_solicitor_contact_id])
    other_solicitor_contact = db.relationship(
        'Contact', foreign_keys=[other_solicitor_contact_id])

    @property
    def the_property(self):
        """The property this transaction is about, from one place only.

        An instruction already carries its own property. A transaction filed
        against one takes the property from there rather than keeping a second
        answer of its own — the address, the postcode and the floor area are
        the property's, and correcting them on the property record corrects
        them here. Only a transaction filed against no instruction keeps a
        property of its own, because then there is nowhere else for it to come
        from.

        The column is still written on save, so everything that looks a
        transaction up by property goes on working; this is what decides what
        it is written to.
        """
        if self.project is not None and self.project.property is not None:
            return self.project.property
        return self.property

    @property
    def display_value(self):
        if self.value:
            return f"£{self.value:,.0f}"
        return '—'

    @property
    def display_rent(self):
        if self.rent_pa:
            return f"£{self.rent_pa:,.0f} p.a."
        return '—'

    @property
    def parties(self):
        if self.is_sale:
            parts = []
            if self.vendor:
                parts.append(f"Vendor: {self.vendor}")
            if self.purchaser:
                parts.append(f"Purchaser: {self.purchaser}")
            return ' | '.join(parts) if parts else '—'
        else:
            parts = []
            if self.landlord:
                parts.append(f"Landlord: {self.landlord}")
            if self.tenant:
                parts.append(f"Tenant: {self.tenant}")
            return ' | '.join(parts) if parts else '—'

    # ── The money ────────────────────────────────────────────────────────────
    # One place, worked out on demand. Every total on the Transactions page —
    # the cards, the chart, the table — comes through these, so a figure can
    # never disagree with the record it came from.

    @property
    def counterparty(self):
        """The tenant or purchaser, whichever this transaction has."""
        return self.purchaser or self.tenant or None

    @property
    def commission_basis(self):
        """The agreed sum the fee is charged on.

        The agreed figure if one has been entered, otherwise whichever of the
        sale price and the rent the record actually carries. Older records were
        made before there was an agreed-value field, and a sale price is often
        recorded against a transaction typed as leasehold and the other way
        round, so the type is a preference here rather than a rule. Every
        figure comes off the record; nothing is estimated.
        """
        if self.agreed_value:
            return float(self.agreed_value)
        sale, rent = float(self.value or 0.0), float(self.rent_pa or 0.0)
        if self.is_sale:
            return sale or rent
        return rent or sale

    @property
    def basis_source(self):
        """Which figure the fee is being charged on, for the record to say."""
        if self.agreed_value:
            return 'the agreed value'
        if not self.commission_basis:
            return None
        sale, rent = float(self.value or 0.0), float(self.rent_pa or 0.0)
        if self.is_sale:
            return 'the sale price' if sale else 'the rent'
        return 'the rent' if rent else 'the sale price'

    @property
    def charges_fixed_fee(self):
        """Whether this transaction is on a fixed fee rather than a percentage.

        A record made before the fee basis existed carries no choice at all, so
        whichever figure was actually filled in decides it. That stops a fee
        someone has plainly entered from being read as nothing.
        """
        fixed, percent = self.fixed_fee_effective, self.fee_percent_effective
        if self.fee_type == 'Fixed':
            return bool(fixed) or not percent
        if self.fee_type == 'Percentage':
            return not percent and bool(fixed)
        return bool(fixed) and not percent

    @property
    def net_commission(self):
        """Our fee, before VAT.

        Where the transaction records no fee of its own, the instruction's is
        used — it was agreed when the property was taken on, and asking for it
        again on every deal is how the two come to disagree. Anything set on
        the transaction always wins, so a one-off rate is still a one-off rate.
        """
        # What was actually invoiced wins over what the rate would have made
        # it: once a bill has gone out, that is the fee. It is only ever set
        # when an invoice is raised, so a deal still in play is unaffected.
        if self.commission_invoiced is not None:
            return round(float(self.commission_invoiced), 2)
        if self.charges_fixed_fee:
            return round(float(self.fixed_fee_effective or 0.0), 2)
        percent = self.fee_percent_effective
        if percent:
            return round(self.commission_basis * float(percent) / 100.0, 2)
        return 0.0

    @property
    def applicable_vat_rate(self):
        return VAT_RATE_DEFAULT if self.vat_rate is None else float(self.vat_rate)

    @property
    def vat_amount(self):
        return round(self.net_commission * self.applicable_vat_rate / 100.0, 2)

    @property
    def total_invoice(self):
        return round(self.net_commission + self.vat_amount, 2)

    @property
    def commission_received(self):
        """Only money actually recorded as received, each payment once."""
        return round(sum(float(p.amount or 0.0) for p in self.payments), 2)

    @property
    def outstanding(self):
        return round(self.total_invoice - self.commission_received, 2)

    @property
    def counts_towards_totals(self):
        """Whether this transaction belongs in the firm's figures at all.

        A transaction that fell through or was archived earned nothing and is
        left out of every total, which is what makes the dashboard recalculate
        the moment its status changes.
        """
        return self.status not in TRANSACTION_EXCLUDED

    @property
    def has_completed(self):
        """Reached completion: a completion date and a post-completion status."""
        return bool(self.completion_date) and self.status in TRANSACTION_COMPLETED

    @property
    def is_billed(self):
        """Invoiced. A draft is never counted as billed, even if dated."""
        return bool(self.invoice_date) and self.counts_towards_totals \
            and self.status != 'Draft'

    @property
    def is_overdue(self):
        return bool(self.payment_due_date and self.outstanding > 0.005
                    and self.payment_due_date < date.today())

    @property
    def client_display(self):
        """Who the transaction is for: the linked organisation, or the name
        typed before organisations were linked."""
        live = [r for r in getattr(self, 'organisation_links', [])
                if r.role == 'Client' and r.is_current]
        if live:
            return live[0].organisation.display_name
        return self.client or None

    @property
    def fee_earner_display(self):
        """The fee earner's full name, or whatever was recorded before."""
        return fee_earner_name(self.fee_earner_id, self.fee_earner)

    @property
    def taker_display(self):
        """The tenant's or buyer's name: the linked record first, then the text.

        The owner's side is read this way, so the other side is too -- neither
        can be shown one way on the list and another on the record.
        """
        return resolve_taker(self)[1]

    # ── Which deal this is, and what the two sides are called ──────────────
    # A letting has a landlord and a tenant. A sale has a seller and a buyer.
    # They are never mixed, and nothing is called a "client" — that said who we
    # invoiced, not what somebody is to the deal.
    #
    # Where the transaction belongs to an instruction, the instruction decides:
    # a project To Let cannot produce a sale. That is the point of linking them.

    @property
    def is_sale(self):
        if self.project is not None and self.project.decides_deal_kind:
            return self.project.is_sale
        return transaction_kind(self.transaction_type) == 'Sale'

    @property
    def is_letting(self):
        return not self.is_sale

    @property
    def deal_kind(self):
        return 'sale' if self.is_sale else 'letting'

    @property
    def owner_display(self):
        """The owner's name, wherever the CRM records it.

        One answer, used by the list and the record alike, so the two cannot
        show different owners for the same deal.
        """
        return resolve_owner(self)[1]

    @property
    def owner_source(self):
        """Where the owner was read from, for a page that wants to say."""
        return resolve_owner(self)[2]

    @property
    def kind_label(self):
        """The word to show for this deal, anywhere it is shown.

        Worked out the same way the record lays its fields out, so the list and
        the record can never disagree about what kind of deal it is.
        """
        return 'Sale' if self.is_sale else 'Letting'

    @property
    def party_roles(self):
        """The two sides of this deal, in order: whose property, then who takes it.

        Returned as (role, stored value, which column holds it) so a page can
        label the field and read the name that was typed in before without
        knowing anything about which kind of deal it is looking at.
        """
        if self.is_sale:
            return [('Seller', self.vendor, 'vendor'),
                    ('Buyer', self.purchaser, 'purchaser')]
        return [('Landlord', self.landlord, 'landlord'),
                ('Tenant', self.tenant, 'tenant')]

    @property
    def is_settled(self):
        """Done and paid for: completed, invoiced, and nothing outstanding.

        The point at which a deal stops being work in progress and becomes a
        record of what happened — which is when its details are worth showing
        beside the paperwork rather than only on the transaction.
        """
        return bool(self.has_completed and self.is_billed
                    and self.outstanding <= 0.005)

    @property
    def summary_lines(self):
        """The deal, in the handful of facts somebody opening the file wants.

        Read from the record every time. Nothing here is stored a second time,
        so a figure corrected on the transaction is corrected here.
        """
        owner_role, taker_role = (r for r, _, _ in self.party_roles)
        money = lambda v: money_gbp(v) if v else None

        def party(role, typed):
            """Who held that side. The linked organisation first — that is the
            record — falling back to whatever was typed before they were linked."""
            link = current_org_link(role, transaction_id=self.id)
            if link is None:
                return typed
            who = link.contact or link.organisation.main_contact
            name = link.organisation.display_name
            return f'{name} ({who.full_name})' if who else name

        out = [
            ('Reference', self.reference),
            ('Kind', transaction_kind(self.transaction_type)),
            ('Status', self.status),
            (owner_role, party(owner_role, self.owner_side)),
            (taker_role, party(taker_role, self.taker_side)),
            ('Sale price' if self.is_sale else 'Rent per annum',
             money(self.value if self.is_sale else self.rent_pa)),
            ('Commission', money(self.net_commission)),
            ('VAT', money(self.vat_amount)),
            ('Invoice total', money(self.total_invoice)),
            ('Received', money(self.commission_received)),
            ('Invoice number', self.invoice_number),
            ('Invoiced', self.invoice_date.strftime('%d %b %Y') if self.invoice_date else None),
            ('Completed', self.completion_date.strftime('%d %b %Y')
             if self.completion_date else None),
        ]
        if self.is_letting:
            out += [('Lease start', self.lease_start.strftime('%d %b %Y')
                     if self.lease_start else None),
                    ('Lease end', self.lease_end.strftime('%d %b %Y')
                     if self.lease_end else None),
                    ('Break', self.next_break_date.strftime('%d %b %Y')
                     if self.next_break_date else ('No break' if self.no_break else None))]
        return [(label, value) for label, value in out if value]

    @property
    def owner_side(self):
        """Whoever owns the property in this deal — the landlord, or the seller."""
        return self.landlord if self.is_letting else self.vendor

    # ── What the instruction already knows ─────────────────────────────────
    # These are read, not stored. The floor area of a building is a fact about
    # the building, and copying it onto every transaction is how one property
    # ends up with three different sizes. If the instruction is corrected, the
    # transaction is correct with it.

    @property
    def listing(self):
        """The unit this deal is on, where the instruction has one."""
        if not self.project_id:
            return None
        return (Listing.query.filter_by(project_id=self.project_id)
                .order_by(Listing.id).first())

    @property
    def size(self):
        """The floor area, from the unit if there is one, else the building."""
        unit = self.listing
        if unit is not None and unit.size:
            return unit.size
        prop = self.property
        return prop.size if prop is not None else None

    @property
    def size_display(self):
        return format_size(self.size)

    @property
    def unit_name(self):
        unit = self.listing
        return unit.unit_name if unit is not None else None

    @property
    def fee_percent_effective(self):
        """The fee rate: this deal's, or the instruction's where none is set."""
        if self.fee_percent is not None:
            return self.fee_percent
        return self.project.fee_percent if self.project else None

    @property
    def fixed_fee_effective(self):
        if self.fixed_fee is not None:
            return self.fixed_fee
        return self.project.fee_fixed if self.project else None

    @property
    def taker_side(self):
        """Whoever takes it — the tenant, or the buyer."""
        return self.tenant if self.is_letting else self.purchaser

    @property
    def stage(self):
        """How far the transaction has got, apart from the money.

        A transaction that has been billed or paid must have completed to get
        there, so it still reads as Completed. Somebody looking at the
        Organiser can see that a deal completed as well as whether the
        commission has come in.
        """
        status = self.status or 'Draft'
        if status in TRANSACTION_EXCLUDED:
            return status              # fallen through or archived is the whole story
        return STATUS_TO_STAGE.get(status, status)

    @property
    def payment_state(self):
        """Where the money has got to, from what is actually recorded.

        The same invoice and payment rules the Transactions page uses, so the
        two can never disagree. Completing a deal does not pay its invoice, so
        a completed transaction with no invoice reads as Not Billed.
        """
        if not self.is_billed:
            return 'Not Billed'
        total, received = self.total_invoice, self.commission_received
        if received <= 0.005:
            return 'Commission Billed'
        if received + 0.005 < total:
            return 'Part Paid'
        return 'Paid'

    @property
    def shows_payment_state(self):
        """Whether a payment position is worth showing at all.

        Nothing was ever going to be billed on a deal that fell through or was
        archived, so saying "Not Billed" about it would only mislead.
        """
        return self.counts_towards_totals

    @property
    def fee_basis_label(self):
        """How the fee is charged, said plainly so the sum is never a mystery."""
        if self.charges_fixed_fee:
            return (f'Fixed {money_gbp(self.fixed_fee_effective)}'
                    if self.fixed_fee_effective else 'Fixed fee')
        if self.fee_percent_effective:
            return f'{self.fee_percent_effective:g}%'
        return 'No fee entered'


class CommissionTarget(db.Model):
    """What the office is aiming to bill in a month, a quarter or a year.

    Targets are held per period rather than as one figure, so a busy quarter
    can be aimed at differently from a quiet one. A quarter or a year with no
    target of its own is added up from the months inside it, so entering
    twelve monthly targets is enough on its own.
    """
    __tablename__ = 'commission_targets'
    id          = db.Column(db.Integer, primary_key=True)
    period_type = db.Column(db.String(10), nullable=False)   # month / quarter / year
    period_key  = db.Column(db.String(10), nullable=False)   # 2026-08 / 2026-Q3 / 2026
    amount      = db.Column(db.Float, nullable=False)
    set_by      = db.Column(db.String(80))
    set_at      = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('period_type', 'period_key',
                                          name='uq_target_period'),)


class TransactionPayment(db.Model):
    """One payment received against a transaction's invoice.

    Payments are rows rather than a running total on the transaction, so a
    part payment is recorded as itself and the same money cannot be counted
    twice by saving the record again.
    """
    __tablename__ = 'transaction_payments'
    id             = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'),
                               nullable=False, index=True)
    amount         = db.Column(db.Float, nullable=False)
    received_on    = db.Column(db.Date, index=True)
    method         = db.Column(db.String(40))
    reference      = db.Column(db.String(80))
    note           = db.Column(db.String(255))
    recorded_by    = db.Column(db.String(80))
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)


class TransactionDocument(db.Model):
    """A file kept against a transaction. The file itself is loaded only when
    somebody asks for it, so listing a transaction never pulls it out."""
    __tablename__ = 'transaction_documents'
    id             = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'),
                               nullable=False, index=True)
    kind           = db.Column(db.String(40))       # Invoice, Terms, Contract…
    filename       = db.Column(db.String(255))
    size           = db.Column(db.Integer)
    data           = db.deferred(db.Column(db.LargeBinary))
    uploaded_by    = db.Column(db.String(80))
    uploaded_at    = db.Column(db.DateTime, default=datetime.utcnow)


# ── CRM Models ─────────────────────────────────────────────────────────────

# CRM applicant/contact + organisation lifecycle statuses (one shared vocabulary).
CONTACT_STATUSES = [
    'New Enquiry', 'Active Requirement', 'Prospect', 'Under Offer',
    'Current Tenant', 'Requirement Satisfied', 'Inactive', 'Archived',
]
# Statuses hidden from the default "active" list views.
ARCHIVED_STATUSES = ['Archived']


# ── Organisations and the roles they play ────────────────────────────────────
#
# A company is one record. Landlord, tenant, client, applicant, vendor and
# purchaser are things it *does*, not things it *is*, so each one is a row in
# organisation_roles pointing back at the same organisation. That is what lets
# Marsden Estates be the landlord of one building and the tenant of another
# without existing twice.

ORG_TYPES = [
    'Landlord', 'Tenant', 'Applicant', 'Seller', 'Buyer',
    'Property company', 'Managing agent', 'Solicitor', 'Surveyor',
    'Contractor', 'Supplier', 'Introducer', 'Other',
]

# What the business actually does, as distinct from ORG_TYPES above, which is
# the part it plays in OUR dealings: a restaurant is a Food and beverage
# business and may be a Tenant at the same time.
#
# One entry per icon in templates/crm/_category_icons.html, spelled the same
# way — the icon macro matches on this text, so a category added here without
# an icon falls back to the neutral building rather than breaking.
BUSINESS_CATEGORIES = [
    'Retail',
    'Food and beverage',
    'Office / Professional services',
    'Construction and property',
    'Industrial and manufacturing',
    'Logistics and distribution',
    'Health and medical',
    'Beauty and wellness',
    'Fitness and leisure',
    'Technology and IT',
    'Creative and media',
    'Education',
    'Finance and insurance',
    'Hospitality',
    'Other',
]

# Offered on every form that edits a company, the same way OFFER_STATUSES and
# PROGRESSION_STAGES are, so the two pages that build an organisation cannot
# drift apart on the list.
app.jinja_env.globals['BUSINESS_CATEGORIES'] = BUSINESS_CATEGORIES

# One status at a time, and always shown in words. Colour only ever supports
# the word; it never carries the meaning on its own.
ORG_STATUSES = [
    ('Prospect',         'Potential client or business relationship'),
    ('Active',           'Involved in current agency activity'),
    ('Searching',        'Has an active property requirement'),
    ('Under Offer',      'Connected to an agreed offer or progressing transaction'),
    ('Current Client',   'Has a current instruction or active professional relationship'),
    ('Current Occupier', 'Occupies a linked property'),
    ('Past Client',      'Previously completed business with the agency'),
    ('Inactive',         'Valid record with no current activity'),
    ('Do Not Contact',   'Excluded from marketing and routine communications'),
    ('Archived',         'Retained for history but hidden from active lists'),
]
ORG_STATUS_NAMES = [name for name, _ in ORG_STATUSES]

# Kept off the active lists, but never deleted.
ORG_HIDDEN_STATUSES = {'Archived'}

# Never emailed in bulk, whatever a marketing list says.
ORG_NO_CONTACT = 'Do Not Contact'

# The relationships an organisation can hold, and what each one attaches to.
# The four sides of the two deals this office does, plus somebody still
# looking. "Client" is gone: it said who we invoiced, not what somebody is to a
# deal, and it made a landlord and a seller look like the same thing. Vendor
# and Purchaser are now Seller and Buyer, the words the rest of the CRM uses.
ORG_ROLES = [
    ('Landlord',  'Owns the property in a letting'),
    ('Tenant',    'Takes the property in a letting'),
    ('Seller',    'Owns the property in a sale'),
    ('Buyer',     'Takes the property in a sale'),
    ('Applicant', 'Searching for property'),
]

# What older records were filed under, and what each now means. Nothing is
# rewritten on sight — a role is only remapped where the deal it belongs to
# says which it is. See _migrate_retire_client.
ORG_ROLE_LEGACY = {'Vendor': 'Seller', 'Purchaser': 'Buyer'}
ORG_ROLE_NAMES = [name for name, _ in ORG_ROLES]


class Organisation(db.Model):
    __tablename__ = 'organisations'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False)
    # Kept for the records that already carry it. The types a company holds now
    # live in organisation_types, because a company usually holds several.
    org_type = db.Column(db.String(50))
    status = db.Column(db.String(30), default='Prospect')
    address = db.Column(db.String(255))
    postcode = db.Column(db.String(20))
    phone = db.Column(db.String(50))
    email = db.Column(db.String(120))
    website = db.Column(db.String(200))
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # ── Essential details ──
    trading_name    = db.Column(db.String(255))
    legal_name      = db.Column(db.String(255))
    fee_earner      = db.Column(db.String(120), index=True)   # kept: what was typed before
    fee_earner_id   = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    source          = db.Column(db.String(120))     # how they came to us
    main_contact_id = db.Column(db.Integer, db.ForeignKey('contacts.id'))

    # ── Company information ──
    company_number     = db.Column(db.String(40), index=True)
    vat_number         = db.Column(db.String(40))
    registered_address = db.Column(db.String(400))
    trading_address    = db.Column(db.String(400))
    companies_house_status = db.Column(db.String(60))
    incorporated_on    = db.Column(db.Date)
    nature_of_business = db.Column(db.String(255))

    # ── AML and compliance ── (read and written under permission)
    aml_status         = db.Column(db.String(40))
    aml_reviewed_on    = db.Column(db.Date)
    beneficial_owners  = db.Column(db.Text)
    verification_notes = db.Column(db.Text)
    marketing_consent  = db.Column(db.Boolean, default=False)

    # ── Accounts ──
    accounts_contact = db.Column(db.String(255))
    accounts_email   = db.Column(db.String(255))
    invoice_address  = db.Column(db.String(400))
    payment_terms    = db.Column(db.String(120))
    vat_status       = db.Column(db.String(60))
    accounts_notes   = db.Column(db.Text)

    # ── How the company is shown ──────────────────────────────────────────
    # A logo, a business category, or neither: the tile falls back from one to
    # the next so a row is never empty and never changes height. See
    # templates/crm/_org_logo.html.
    #
    # The logo lives in the database rather than on disk because Railway's
    # filesystem does not survive a deploy. It is deliberately NOT a
    # ListingPhoto: a company logo and a property photograph are different
    # things and must never be served from each other's id.
    business_category = db.Column(db.String(60), index=True)
    logo_data   = db.Column(db.LargeBinary)
    logo_mime   = db.Column(db.String(60))
    logo_source = db.Column(db.String(20))     # 'upload' | 'website'
    logo_origin = db.Column(db.String(400))    # where a fetched one came from
    logo_tried_on = db.Column(db.Date)         # so a failure is not retried
    logo_note   = db.Column(db.String(200))    # why a lookup found nothing

    contacts = db.relationship('Contact', backref='organisation', lazy=True,
                               foreign_keys='Contact.organisation_id')
    main_contact = db.relationship('Contact', foreign_keys=[main_contact_id])
    types = db.relationship('OrganisationType', backref='organisation',
                            lazy=True, cascade='all, delete-orphan')
    roles = db.relationship('OrganisationRole', backref='organisation',
                            lazy=True, cascade='all, delete-orphan')
    requirements = db.relationship('OrganisationRequirement', backref='organisation',
                                   lazy=True, cascade='all, delete-orphan')

    @property
    def type_names(self):
        """Every type this organisation holds, in the order they are offered."""
        held = {t.name for t in self.types}
        if self.org_type:
            held.add(self.org_type)          # whatever the record already carried
        return [t for t in ORG_TYPES if t in held] + sorted(held - set(ORG_TYPES))

    @property
    def display_name(self):
        return self.trading_name or self.name

    @property
    def do_not_contact(self):
        """Never to be emailed in bulk. Checked on the server, not in a list."""
        return self.status == ORG_NO_CONTACT

    @property
    def is_archived(self):
        return self.status in ORG_HIDDEN_STATUSES

    @property
    def current_roles(self):
        return [r for r in self.roles if r.is_current]

    @property
    def former_roles(self):
        return [r for r in self.roles if not r.is_current]

    def roles_of(self, role):
        return [r for r in self.roles if r.role == role]


class OrganisationType(db.Model):
    """One of the things an organisation is. A company usually holds several."""
    __tablename__ = 'organisation_types'
    id = db.Column(db.Integer, primary_key=True)
    organisation_id = db.Column(db.Integer, db.ForeignKey('organisations.id'),
                                nullable=False, index=True)
    name = db.Column(db.String(60), nullable=False)
    __table_args__ = (db.UniqueConstraint('organisation_id', 'name',
                                          name='uq_org_type'),)


# What a person can be to us. A contact is a person; a role is something they
# are doing, and somebody can be doing several at once — a landlord who is also
# buying is one person with two roles, not two records.
CONTACT_ROLES = [
    ('Tenant',              'Occupies a property'),
    ('Prospective Tenant',  'Looking to rent'),
    ('Landlord',            'Lets a property through us'),
    ('Prospective Landlord', 'May instruct us to let'),
    ('Buyer',               'Looking to buy'),
    # 'Seller', not 'Vendor'. CONTACT_TYPES says Seller and so does the rest of
    # the CRM; while the role list said Vendor, giving somebody the role their
    # type names quietly did nothing for a seller, because the name it looked
    # for was not on this list. Roles already recorded are renamed on start-up.
    ('Seller',              'Selling a property'),
    ('Investor',            'Buying to hold'),
    ('Agent',               'Acting for another party'),
]
CONTACT_ROLE_NAMES = [name for name, _hint in CONTACT_ROLES]

# Which roles carry what. A tenancy has dates; a search has a budget and an
# area. The form shows only what the chosen role actually uses.
ROLE_WANTS_DATES = {'Tenant', 'Landlord'}
ROLE_WANTS_SEARCH = {'Prospective Tenant', 'Buyer', 'Investor'}


class ContactRole(db.Model):
    """One thing a contact is doing, with the detail that role needs.

    Modelled on OrganisationRole, which already does this for companies, so a
    person and a company behave the same way.

    A role is assigned, not guessed. It sits alongside the relationships the
    CRM derives — the properties somebody is recorded against — rather than
    replacing them: one says what we have been told, the other what is on
    record. Ending a role sets its end date and the row stays, because what
    somebody used to be is part of their history.
    """
    __tablename__ = 'contact_roles'
    id = db.Column(db.Integer, primary_key=True)
    contact_id = db.Column(db.Integer, db.ForeignKey('contacts.id'),
                           nullable=False, index=True)
    role = db.Column(db.String(40), nullable=False, index=True)

    # What it is about, where that is known. All optional: somebody can be a
    # Buyer before there is anything to buy.
    property_id    = db.Column(db.Integer, db.ForeignKey('properties.id'))
    project_id     = db.Column(db.Integer, db.ForeignKey('projects.id'))
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'))
    organisation_id = db.Column(db.Integer, db.ForeignKey('organisations.id'))

    # A tenancy or an instruction runs between dates.
    start_date = db.Column(db.Date)
    end_date   = db.Column(db.Date)

    # A search has a budget, an area and a size.
    budget_min  = db.Column(db.Float)
    budget_max  = db.Column(db.Float)
    budget_unit = db.Column(db.String(10))     # pa / pcm / sale
    target_area = db.Column(db.String(160))
    size_min    = db.Column(db.Float)
    size_max    = db.Column(db.Float)

    notes      = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    contact = db.relationship('Contact', backref=db.backref(
        'roles', lazy=True, cascade='all, delete-orphan',
        order_by='ContactRole.created_at'))
    linked_property = db.relationship('Property', lazy=True)
    linked_project = db.relationship('Project', lazy=True)
    organisation = db.relationship('Organisation', lazy=True)

    @property
    def is_current(self):
        """Whether this role is still running.

        No end date means it is. An end date of today means it has ended:
        pressing "End it" should take effect at once rather than leaving the
        role listed as current for the rest of the day.
        """
        return not self.end_date or self.end_date > date.today()

    @property
    def wants_dates(self):
        return self.role in ROLE_WANTS_DATES

    @property
    def wants_search(self):
        return self.role in ROLE_WANTS_SEARCH

    @property
    def summary(self):
        """The one line that goes on a card, built from whatever is filled in."""
        bits = []
        if self.linked_property:
            bits.append(self.linked_property.address)
        elif self.linked_project:
            bits.append(self.linked_project.name)
        if self.target_area:
            bits.append(self.target_area)
        if self.budget_max:
            unit = {'pa': 'per annum', 'pcm': 'per month'}.get(self.budget_unit, '')
            bits.append(f'up to {money_gbp(self.budget_max)} {unit}'.strip())
        if self.start_date:
            span = self.start_date.strftime('%b %Y')
            if self.end_date:
                span += f' to {self.end_date.strftime("%b %Y")}'
            bits.append(span)
        return ' · '.join(bits)

    def __repr__(self):
        return f'<ContactRole {self.role} contact={self.contact_id}>'


class OrganisationRole(db.Model):
    """One relationship between an organisation and something in the CRM.

    The role, what it attaches to, who to speak to about it and when it ran.
    Ending a relationship sets its end date; the row stays, because what a
    company used to be is part of its history.
    """
    __tablename__ = 'organisation_roles'
    id = db.Column(db.Integer, primary_key=True)
    organisation_id = db.Column(db.Integer, db.ForeignKey('organisations.id'),
                                nullable=False, index=True)
    role = db.Column(db.String(30), nullable=False, index=True)

    property_id    = db.Column(db.Integer, db.ForeignKey('properties.id'))
    project_id     = db.Column(db.Integer, db.ForeignKey('projects.id'))
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'))
    # The contact for this relationship, which need not be the organisation's
    # general main contact — a different person often handles each building.
    contact_id     = db.Column(db.Integer, db.ForeignKey('contacts.id'))

    start_date = db.Column(db.Date)
    end_date   = db.Column(db.Date)
    notes      = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80))
    ended_by   = db.Column(db.String(80))

    property_ref = db.relationship('Property', foreign_keys=[property_id])
    project      = db.relationship('Project', foreign_keys=[project_id])
    transaction  = db.relationship('Transaction', foreign_keys=[transaction_id])
    contact      = db.relationship('Contact', foreign_keys=[contact_id])

    @property
    def is_current(self):
        """Still running: no end date, or one that has not arrived."""
        return self.end_date is None or self.end_date > date.today()

    @property
    def attached_to(self):
        """What this relationship is about, whichever kind it is."""
        return self.property_ref or self.project or self.transaction


class OrganisationRequirement(db.Model):
    """What an organisation is looking for. It may be looking for more than
    one thing at once, so this is a table rather than a set of columns."""
    __tablename__ = 'organisation_requirements'
    id = db.Column(db.Integer, primary_key=True)
    organisation_id = db.Column(db.Integer, db.ForeignKey('organisations.id'),
                                nullable=False, index=True)
    title          = db.Column(db.String(160))
    locations      = db.Column(db.String(400))
    property_type  = db.Column(db.String(120))
    intended_use   = db.Column(db.String(160))
    use_class      = db.Column(db.String(60))
    size_min       = db.Column(db.Float)
    size_max       = db.Column(db.Float)
    rent_min       = db.Column(db.Float)
    rent_max       = db.Column(db.Float)
    price_min      = db.Column(db.Float)
    price_max      = db.Column(db.Float)
    tenure         = db.Column(db.String(30))      # Lease / Purchase / Either
    occupation_from = db.Column(db.Date)
    lease_length   = db.Column(db.String(120))
    extra          = db.Column(db.Text)
    active         = db.Column(db.Boolean, default=True)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)


class Contact(db.Model):
    __tablename__ = 'contacts'
    id = db.Column(db.Integer, primary_key=True)
    first_name = db.Column(db.String(100), nullable=False)
    last_name = db.Column(db.String(100), nullable=False)
    job_title = db.Column(db.String(100))
    organisation_id = db.Column(db.Integer, db.ForeignKey('organisations.id'), nullable=True)
    phone = db.Column(db.String(50))
    mobile = db.Column(db.String(50))
    email = db.Column(db.String(120))
    # Where this person lives, as opposed to where they work. A landlord
    # who is an individual is invoiced here; the company address belongs
    # to their organisation and is not duplicated onto them.
    address      = db.Column(db.String(400))
    postcode     = db.Column(db.String(20))
    contact_type = db.Column(db.String(50))
    # Free labels, comma separated: "Key account, Kings Road, Christmas card".
    # Tags say what somebody is to us; a role says what they are doing.
    tags         = db.Column(db.Text)
    notes        = db.Column(db.Text)
    # Which Outlook contact this one is mirrored to, if it has been.
    ms_contact_id  = db.Column(db.String(255))
    ms_synced_at   = db.Column(db.DateTime)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)
    # Applicant requirements (for matching)
    req_category      = db.Column(db.String(20))   # commercial / residential
    req_property_type = db.Column(db.String(100))  # e.g. Office Suite, Apartment
    req_use_class     = db.Column(db.String(30))   # office / retail / industrial
    req_area          = db.Column(db.String(200))  # preferred area(s), comma separated
    req_size_min      = db.Column(db.Float)
    req_size_max      = db.Column(db.Float)
    req_budget_min    = db.Column(db.Float)
    req_budget_max    = db.Column(db.Float)
    req_budget_unit   = db.Column(db.String(10))   # pa / pcm / sale
    req_notes         = db.Column(db.Text)          # special requirements
    # The requirement's own state. It belongs to what they are looking for,
    # not to the person: somebody can stop looking without ceasing to be a
    # tenant, and a satisfied requirement should stop matching properties
    # without archiving the contact.
    req_status        = db.Column(db.String(30))
    req_use           = db.Column(db.String(120))   # what they intend to do there
    # Lifecycle status + follow-up / requirement extras
    status            = db.Column(db.String(30), default='Prospect')
    preferred_move_in = db.Column(db.Date)
    lease_length      = db.Column(db.String(50))
    assigned_agent    = db.Column(db.String(100))   # kept: what was typed before
    fee_earner_id     = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    last_contact_date = db.Column(db.Date)
    next_follow_up    = db.Column(db.Date)

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}"

    @property
    def follow_up_overdue(self):
        return bool(self.status not in ARCHIVED_STATUSES
                    and self.next_follow_up and self.next_follow_up < date.today())

    @property
    def last_activity(self):
        return self.activities[0] if self.activities else None


class ContactActivity(db.Model):
    """Activity/history log for a contact OR an organisation: status changes, notes,
    and logged interactions. Status changes record old->new with the date/time."""
    __tablename__ = 'contact_activities'
    id = db.Column(db.Integer, primary_key=True)
    contact_id      = db.Column(db.Integer, db.ForeignKey('contacts.id'), nullable=True)
    organisation_id = db.Column(db.Integer, db.ForeignKey('organisations.id'), nullable=True)
    kind       = db.Column(db.String(30), default='note')  # status_change / note / interaction / enquiry
    body       = db.Column(db.Text)
    old_status = db.Column(db.String(30))
    new_status = db.Column(db.String(30))
    author     = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    contact = db.relationship('Contact', backref=db.backref(
        'activities', lazy=True, cascade='all, delete-orphan',
        order_by='ContactActivity.created_at.desc()'))
    organisation = db.relationship('Organisation', backref=db.backref(
        'activities', lazy=True, cascade='all, delete-orphan',
        order_by='ContactActivity.created_at.desc()'))


class Enquiry(db.Model):
    __tablename__ = 'enquiries'
    id = db.Column(db.Integer, primary_key=True)
    subject = db.Column(db.String(255), nullable=False)
    enquiry_type = db.Column(db.String(50))
    status = db.Column(db.String(20), default='Open')  # Open, Won, Lost, On Hold
    source = db.Column(db.String(30))  # Website / Zoopla / Rightmove / Email / Manual
    property_id = db.Column(db.Integer, db.ForeignKey('properties.id'), nullable=True)
    contact_id = db.Column(db.Integer, db.ForeignKey('contacts.id'), nullable=True)
    organisation_id = db.Column(db.Integer, db.ForeignKey('organisations.id'), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=True)
    fee_earner = db.Column(db.String(100))   # kept: what was typed before
    fee_earner_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    # Somebody who has just rung in is not on the CRM yet, so the form cannot
    # ask which existing contact they are. What they say is typed straight onto
    # the enquiry; a Contact record can be made from it afterwards, and
    # contact_id above is filled in when there is one.
    caller_name    = db.Column(db.String(120))
    caller_company = db.Column(db.String(120))
    caller_phone   = db.Column(db.String(40))
    caller_email   = db.Column(db.String(120))
    received_date = db.Column(db.Date)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Applicant requirements
    req_size_min    = db.Column(db.Float)
    req_size_max    = db.Column(db.Float)
    req_budget_min  = db.Column(db.Float)
    req_budget_max  = db.Column(db.Float)
    req_budget_unit = db.Column(db.String(10))  # pa / pcm / sale
    req_use_class   = db.Column(db.String(30))
    req_category    = db.Column(db.String(20))  # commercial / residential
    req_area          = db.Column(db.String(120))  # preferred location
    req_property_type = db.Column(db.String(60))
    req_tenure        = db.Column(db.String(20))   # lease / purchase / either
    req_occupation_date = db.Column(db.Date)       # when they want to be in
    req_notes         = db.Column(db.Text)         # anything else they have asked for
    # How the applicant prefers to be reached, and how hard this is being pushed
    preferred_contact = db.Column(db.String(20))   # phone / email / mobile / post
    priority          = db.Column(db.String(10))   # High / Medium / Low
    # Follow-up tracking
    last_contact_date = db.Column(db.Date)
    next_follow_up    = db.Column(db.Date)
    next_action       = db.Column(db.String(255))
    next_call_date    = db.Column(db.Date)
    # Kept out of the working list without being deleted.
    archived          = db.Column(db.Boolean, default=False)
    # Where this enquiry has got to, from first contact through to signed
    # heads of terms. See ENQUIRY_STAGES.
    stage             = db.Column(db.String(40), default='Enquiry Received')
    stage_changed_on  = db.Column(db.Date)
    # The property reference the enquiry arrived with, exactly as received —
    # a portal's CR-45, the website's cr-lst-45, an instruction's CR-L004, or
    # the address line the form sent. A record of what came in, never a new
    # reference: the unit's own reference is its instruction's project_ref.
    property_ref_received = db.Column(db.String(255))

    linked_property = db.relationship('Property', backref='enquiries')
    contact = db.relationship('Contact', backref='enquiries')
    organisation = db.relationship('Organisation', backref='enquiries')
    linked_project = db.relationship('Project', backref='enquiries')

    @property
    def traffic_light(self):
        today = date.today()
        if self.status != 'Open':
            return 'grey'
        ref = self.last_contact_date or self.received_date or self.created_at.date()
        days = (today - ref).days
        if self.next_follow_up and today > self.next_follow_up:
            return 'red'
        if days >= 7:
            return 'red'
        if days >= 3:
            return 'amber'
        return 'green'

    @property
    def traffic_emoji(self):
        return {'red': '🔴', 'amber': '🟡', 'green': '🟢', 'grey': '⚪'}.get(self.traffic_light, '⚪')

    # ── The unit enquired about ─────────────────────────────────────────────
    # A unit is an instruction: each instruction carries one listing, and its
    # project_ref is the reference the CRM knows the unit by. So the enquiry's
    # project IS its unit, and nothing here invents a second reference.

    @property
    def unit_listing(self):
        """The advertised unit (listing) on the linked instruction, if any."""
        proj = self.linked_project
        if proj is None or not proj.project_listings:
            return None
        return proj.project_listings[0]

    @property
    def unit_unmatched(self):
        """True when the enquiry is about a property but not linked to its unit.

        A general requirement ("looking for an office in Fulham") is about no
        property at all and is not flagged. Anything that arrived naming a
        property, or that came off a portal, should sit against a unit.
        """
        if self.project_id:
            return False
        return bool(self.property_ref_received or self.property_id
                    or (self.source or '') in PORTAL_SOURCES)


# Where an enquiry from a property portal is filed (Enquiry.source). A portal
# lead is always about one advertised unit.
PORTAL_SOURCES = ('Zoopla', 'Rightmove', 'OnTheMarket')


# The road from an enquiry landing to heads of terms being signed. Order is the
# pipeline order — "next stage" buttons walk down this list.
ENQUIRY_STAGES = [
    'Enquiry Received',
    'Qualified',
    'Viewing Arranged',
    'Viewing Completed',
    'Offer Received',
    'Terms Agreed',
    'Heads of Terms Issued',
    'Heads of Terms Signed',
]
# Off-pipeline outcomes — reachable at any point, and they close the enquiry.
ENQUIRY_STAGES_CLOSED = ['Lost', 'Withdrawn']
ENQUIRY_ALL_STAGES = ENQUIRY_STAGES + ENQUIRY_STAGES_CLOSED


def next_enquiry_stage(stage):
    """The stage after this one, or None at the end of the pipeline."""
    try:
        i = ENQUIRY_STAGES.index(stage or ENQUIRY_STAGES[0])
    except ValueError:
        return None                      # Lost / Withdrawn have no next step
    return ENQUIRY_STAGES[i + 1] if i + 1 < len(ENQUIRY_STAGES) else None


class EnquiryStageEvent(db.Model):
    """One step in an enquiry's progress, kept so the trail can be shown and
    the time between steps measured."""
    __tablename__ = 'enquiry_stage_events'
    id         = db.Column(db.Integer, primary_key=True)
    enquiry_id = db.Column(db.Integer, db.ForeignKey('enquiries.id'), nullable=False)
    stage      = db.Column(db.String(40), nullable=False)
    from_stage = db.Column(db.String(40))
    occurred_on = db.Column(db.Date, default=date.today)
    author     = db.Column(db.String(100))
    note       = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    enquiry = db.relationship('Enquiry', backref=db.backref(
        'stage_events', lazy=True, cascade='all, delete-orphan',
        order_by='EnquiryStageEvent.occurred_on'))


class EnquiryNote(db.Model):
    __tablename__ = 'enquiry_notes'
    id = db.Column(db.Integer, primary_key=True)
    enquiry_id = db.Column(db.Integer, db.ForeignKey('enquiries.id'), nullable=False)
    direction     = db.Column(db.String(20))  # inbound / outbound / note
    subject       = db.Column(db.String(255))
    body          = db.Column(db.Text, nullable=False)
    author        = db.Column(db.String(100))
    ms_message_id = db.Column(db.String(500), unique=True, nullable=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)

    enquiry = db.relationship('Enquiry', backref=db.backref('notes_chain', lazy=True,
                              cascade='all, delete-orphan',
                              order_by='EnquiryNote.created_at'))


FOLDER_LABELS = {
    'instructions':          'Instructions / Basis of Appointment',
    'correspondence':        'Correspondence',
    'documentation':         'Documentation',
    'reports':               'Reports',
    'key_documents':         'Key Documents',
    'financial_calculations':'Financial & Calculations',
    'photographs_images':    'Photographs & Images',
}


class RefCounter(db.Model):
    """The high-water mark for an auto-assigned reference series.

    One row per series. The value only ever counts up, so a number is handed
    out once and never again -- deleting the project it belonged to does not
    release it, and no other project is renumbered to fill the gap.
    """
    __tablename__ = 'ref_counters'
    name  = db.Column(db.String(40), primary_key=True)
    value = db.Column(db.Integer, nullable=False, default=0)


class Project(db.Model):
    __tablename__ = 'projects'
    id = db.Column(db.Integer, primary_key=True)
    property_id = db.Column(db.Integer, db.ForeignKey('properties.id'), nullable=True)
    name = db.Column(db.String(255), nullable=False)
    # Assigned by allocate_project_ref() when the project is created and
    # fixed from that moment: never edited, never reissued. Unique so two
    # simultaneous creates cannot land on the same number.
    project_ref = db.Column(db.String(50), unique=True, index=True)
    status = db.Column(db.String(20), default='Active')   # Active, Complete, On Hold
    fee_earner = db.Column(db.String(100))   # kept: what was typed before
    fee_earner_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    # Who the instruction is for. The company beside their name comes from
    # their own contact record, never copied here.
    client_contact_id = db.Column(db.Integer, db.ForeignKey('contacts.id'), index=True)
    client = db.Column(db.String(255))
    instruction_date = db.Column(db.Date)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Extra CRM/Reapit-style fields
    instruction_type  = db.Column(db.String(50))
    fee_percent       = db.Column(db.Float)
    fee_fixed         = db.Column(db.Float)
    available_from    = db.Column(db.Date)
    next_call         = db.Column(db.Date)
    client_phone      = db.Column(db.String(50))
    client_mobile     = db.Column(db.String(50))
    client_email      = db.Column(db.String(120))
    key_contact          = db.Column(db.String(100))
    landlord_name        = db.Column(db.String(255))
    agent_assigned       = db.Column(db.String(100))
    location_description = db.Column(db.Text)

    documents = db.relationship('ProjectDocument', backref='project', lazy=True, cascade='all, delete-orphan')

    @property
    def client_contact(self):
        return Contact.query.get(self.client_contact_id) if self.client_contact_id else None

    @property
    def client_display(self):
        """The client's name, with their company, or the name typed before."""
        linked = self.client_contact
        return contact_label(linked) if linked else (self.client or None)

    def docs_in_folder(self, folder):
        return [d for d in self.documents if d.folder == folder]

    # ── The deal on this instruction ────────────────────────────────────────
    # A project says what the property is on the market for. A transaction says
    # how far the deal has actually got. Both used to be edited separately,
    # which is how an instruction could still read "Under Offer" after its
    # transaction had completed. The transaction is the source of truth for
    # progress now, and everything else reads it from here.

    @property
    def transactions(self):
        """Every transaction recorded against this instruction."""
        return Transaction.query.filter_by(project_id=self.id).all()

    @property
    def live_transaction(self):
        """The deal that speaks for this instruction.

        The furthest along, ignoring anything that fell through or was
        archived — those earned nothing and say nothing about availability. Ties
        go to the most recent, because a second attempt supersedes the first.
        """
        live = [t for t in self.transactions if t.status not in TRANSACTION_EXCLUDED]
        if not live:
            return None
        order = {name: n for n, name in enumerate(TRANSACTION_STAGES)}
        return max(live, key=lambda t: (order.get(t.stage, -1), t.id))

    @property
    def deal_stage(self):
        """How far the deal has got, or None if there is no deal yet."""
        deal = self.live_transaction
        return deal.stage if deal else None

    @property
    def transaction_documents(self):
        """Every document filed against a deal on this instruction.

        The two were kept in separate places, so the paperwork for a letting
        sat on the transaction and the paperwork for the instruction sat on the
        project, and neither view showed the other. They are still stored apart
        — a document belongs to the thing it was filed against — but each view
        now reads both, so opening either shows the whole file.
        """
        out = []
        for deal in self.transactions:
            for doc in deal.documents:
                out.append((deal, doc))
        return sorted(out, key=lambda pair: pair[1].uploaded_at or datetime.min,
                      reverse=True)

    @property
    def settled_transactions(self):
        """Deals that are done and paid for."""
        return [t for t in self.transactions if t.is_settled]

    @property
    def is_sale(self):
        """Whether this instruction is a sale rather than a letting.

        Read through the same classifier the reference numbering uses, so the
        labels that predate the current list -- a project still typed
        "Letting" or "Sale" -- are understood rather than falling through as
        neither. That fall-through is what let a transaction on a letting
        keep a stored type of Sale.
        """
        return project_ref_series(self.instruction_type) == 'sale'

    @property
    def is_letting(self):
        return project_ref_series(self.instruction_type) == 'letting'

    @property
    def decides_deal_kind(self):
        """Whether this instruction settles what kind of deal it can produce.

        An appraisal, a prospect or an archived record does not: a transaction
        hanging off one has to say for itself.
        """
        return project_ref_series(self.instruction_type) in ('sale', 'letting')


class Listing(db.Model):
    """Website listing for a unit/floor/whole building — managed via a Project instruction."""
    __tablename__ = 'listings'
    id                 = db.Column(db.Integer, primary_key=True)
    project_id         = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=True)
    property_id        = db.Column(db.Integer, db.ForeignKey('properties.id'), nullable=True)
    unit_name          = db.Column(db.String(100))    # "Unit 3", "Ground Floor", blank=whole building
    website_listed     = db.Column(db.Boolean, default=True)
    zoopla_listed      = db.Column(db.Boolean, default=False)   # publish to Zoopla feed (separate switch)
    listing_status     = db.Column(db.String(20), default='available')
    featured           = db.Column(db.Boolean, default=False)
    website_category   = db.Column(db.String(20))     # commercial / residential
    use_class          = db.Column(db.String(30))
    residential_use    = db.Column(db.String(30))     # Owner Occupied / HMO / Investment / Vacant
    area               = db.Column(db.String(100))
    listing_price      = db.Column(db.Float)
    listing_price_unit = db.Column(db.String(10))     # pa / pcm / sale / poa
    price_display      = db.Column(db.String(100))
    size               = db.Column(db.Float)
    measurement_type   = db.Column(db.String(10))     # NIA / GIA / GEA
    beds               = db.Column(db.Integer)
    baths              = db.Column(db.Integer)
    photo_id           = db.Column(db.String(100))
    # The one-line headline for this listing, e.g.
    #   GROUND FLOOR OFFICE SPACE | TO LET | FULHAM SW6
    # It is the principal summary on the particulars and the summary sent to
    # Zoopla. There is deliberately only one of it, so the two cannot differ.
    strapline          = db.Column(db.String(400))
    blurb              = db.Column(db.Text)
    lat                = db.Column(db.Float)
    lng                = db.Column(db.Float)
    created_at         = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at           = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    website_published_at = db.Column(db.DateTime)
    zoopla_published_at  = db.Column(db.DateTime)

    # ── Commercial: Define the Space ──
    min_size           = db.Column(db.Float)
    max_size           = db.Column(db.Float)
    measurement_std    = db.Column(db.String(20))     # NIA / GIA / GEA / IPMS 2 / IPMS 3
    total_size         = db.Column(db.Float)
    self_contained     = db.Column(db.Boolean, default=False)
    add_on_factor      = db.Column(db.Float)          # %
    build_status       = db.Column(db.String(50))     # Ready / Spec / Shell / Fitted

    # ── Commercial: Lease Information ──
    set_as_to_let      = db.Column(db.Boolean, default=True)
    lease_type         = db.Column(db.String(50))     # New / Assignment / Sub-lease
    rent_qualifier     = db.Column(db.String(30))     # Quoting / Guideline / Asking
    rent_inclusive     = db.Column(db.String(20))     # Exclusive / Inclusive / N/A
    rent_from          = db.Column(db.Float)          # £ psf
    rent_to            = db.Column(db.Float)          # £ psf
    rent_comment       = db.Column(db.Text)
    rent_on_application= db.Column(db.Boolean, default=False)
    possession_now     = db.Column(db.Boolean, default=False)
    possession_quarter = db.Column(db.String(10))     # Q1 / Q2 / Q3 / Q4
    possession_year    = db.Column(db.Integer)
    possession_comment = db.Column(db.Text)
    lease_length_months= db.Column(db.Integer)
    lease_length_years = db.Column(db.Integer)
    lease_length_comment=db.Column(db.Text)
    inside_1954_act    = db.Column(db.Text)           # Inside / Outside / Contracted Out
    repair_insuring    = db.Column(db.Text)           # FRI / IRI / Internal (long labels)

    # ── Commercial: Sale Information ──
    set_as_for_sale    = db.Column(db.Boolean, default=False)
    sale_price         = db.Column(db.Float)
    sale_price_display = db.Column(db.String(100))

    # ── Rates & Charges ──
    service_charge     = db.Column(db.Float)          # £ psf
    service_charge_na  = db.Column(db.Boolean, default=False)
    service_charge_comment = db.Column(db.Text)
    rateable_value     = db.Column(db.Float)
    rateable_value_na  = db.Column(db.Boolean, default=False)
    rates_multiplier   = db.Column(db.Float)
    rates_payable      = db.Column(db.Float)
    epc_band           = db.Column(db.Text)           # A-G, or "Exempt" / "Not Required"
    epc_band_potential = db.Column(db.Text)
    vat_comment        = db.Column(db.Text)
    legal_fees         = db.Column(db.String(30))     # Each Party / Ingoing / N/A
    parking_ratio      = db.Column(db.String(50))
    parking_rent       = db.Column(db.Float)
    parking_rent_na    = db.Column(db.Boolean, default=False)
    parking_spaces     = db.Column(db.Integer)

    # ── Marketing ──
    summary_text       = db.Column(db.String(140))    # 140-char public summary
    key_points         = db.Column(db.Text)            # JSON list of bullet points
    amenities          = db.Column(db.Text)            # comma-separated tags
    availability_reason= db.Column(db.String(100))

    # ── Website listing criteria (shown on public listing) ──
    key_terms          = db.Column(db.Text)            # short key terms (all types)
    location_description = db.Column(db.Text)          # small location paragraph (all types)
    initial_yield      = db.Column(db.Float)           # % yield, OR cap rate £/sqft when Vacant Possession
    investment_vacant  = db.Column(db.String(20))      # Investment / Vacant Possession — sale
    tenure             = db.Column(db.String(30))      # Freehold / Long Leasehold — sale
    lease_years_remaining = db.Column(db.Integer)      # years left if Long Leasehold

    # ── Brochure & Floor Plan ──
    brochure_data      = db.deferred(db.Column(db.LargeBinary))
    brochure_filename  = db.Column(db.String(255))
    brochure_size      = db.Column(db.Integer)
    floor_plan_data    = db.deferred(db.Column(db.LargeBinary))
    floor_plan_filename= db.Column(db.String(255))
    floor_plan_size    = db.Column(db.Integer)
    epc_data           = db.deferred(db.Column(db.LargeBinary))
    epc_filename       = db.Column(db.String(255))
    epc_size           = db.Column(db.Integer)

    project  = db.relationship('Project',  backref=db.backref('project_listings', lazy=True, cascade='all, delete-orphan'))
    prop     = db.relationship('Property', backref=db.backref(
        'unit_listings', lazy=True, cascade='all, delete-orphan'))

    @property
    def display_title(self):
        addr = ''
        if self.project and self.project.property:
            addr = self.project.property.address
        elif self.prop:
            addr = self.prop.address
        # The address, as it is recorded. The unit name used to be pasted on
        # the front, which is what repeated it for any address that already
        # carried the unit somewhere other than the very start.
        return _normalise_address(addr) or 'Listing'

    @property
    def display_price(self):
        if self.price_display: return self.price_display
        if not self.listing_price or self.listing_price_unit == 'poa': return 'Price on application'
        n = chr(163) + '{:,.0f}'.format(self.listing_price)
        if self.listing_price_unit == 'pa':  return n + ' per annum'
        if self.listing_price_unit == 'pcm': return n + ' pcm'
        if self.listing_price_unit == 'sale': return n
        return n

    # ── Availability ───────────────────────────────────────────────────────
    # Whether a unit is still available is a fact about its deal, not a label
    # somebody remembered to change. Where a transaction exists it answers the
    # question; the stored listing_status is what is left for a listing that
    # has no deal against it yet.

    @property
    def deal(self):
        """The transaction that speaks for this listing, if there is one.

        Normally through the instruction. Where a listing has no instruction
        behind it, a deal on the same property counts — but only when that
        property has this one listing, because a deal on one unit of a building
        says nothing about the others.
        """
        if self.project is not None:
            return self.project.live_transaction
        if not self.property_id:
            return None
        if Listing.query.filter_by(property_id=self.property_id).count() != 1:
            return None
        live = [t for t in Transaction.query.filter_by(property_id=self.property_id).all()
                if t.status not in TRANSACTION_EXCLUDED]
        if not live:
            return None
        order = {name: n for n, name in enumerate(TRANSACTION_STAGES)}
        return max(live, key=lambda t: (order.get(t.stage, -1), t.id))

    @property
    def effective_status(self):
        """What this listing actually is, deal included.

        Reading this rather than listing_status is what stops a unit showing
        as Under Offer after its transaction completed — and what puts it
        under offer on the website the moment the transaction says so.
        """
        deal = self.deal
        stage = deal.stage if deal is not None else None
        if stage is None:
            return (self.listing_status or 'available').lower()
        if stage in TRANSACTION_COMPLETED or stage == 'Completed':
            is_sale = self.project.is_sale if self.project is not None else deal.is_sale
            return 'sold' if is_sale else 'let-agreed'
        if stage in ('Under Offer', 'Terms Agreed', 'Solicitors Instructed'):
            return 'under-offer'
        # Draft or in progress is not yet a commitment, so the listing stands
        # as whatever it was set to.
        return (self.listing_status or 'available').lower()

    @property
    def status_label(self):
        """The availability, written for a person."""
        return {'available': 'Available', 'under-offer': 'Under Offer',
                'let-agreed': 'Let Agreed', 'sold': 'Sold',
                'withdrawn': 'Withdrawn'}.get(self.effective_status,
                                              (self.effective_status or '').title())

    @property
    def is_available(self):
        return self.effective_status == 'available'

    @property
    def status_is_derived(self):
        """True when the deal is setting the status rather than the listing.

        The record says so on the page, because otherwise a status that cannot
        be edited looks like a bug rather than a decision.
        """
        return bool(self.deal is not None
                    and self.effective_status != (self.listing_status or 'available').lower())


class ListingPhoto(db.Model):
    """Individual photo attached to a listing."""
    __tablename__ = 'listing_photos'
    id         = db.Column(db.Integer, primary_key=True)
    listing_id = db.Column(db.Integer, db.ForeignKey('listings.id'), nullable=False)
    file_data  = db.deferred(db.Column(db.LargeBinary, nullable=False))
    filename   = db.Column(db.String(255))
    file_mime  = db.Column(db.String(100))
    file_size  = db.Column(db.Integer)
    caption    = db.Column(db.String(255))
    sort_order = db.Column(db.Integer, default=0)
    uploaded_at= db.Column(db.DateTime, default=datetime.utcnow)

    listing = db.relationship('Listing', backref=db.backref('photos', lazy=True,
                              cascade='all, delete-orphan', order_by='ListingPhoto.sort_order'))


class ProjectDocument(db.Model):
    __tablename__ = 'project_documents'
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    folder = db.Column(db.String(50), nullable=False)
    document_name = db.Column(db.String(255), nullable=False)
    notes = db.Column(db.Text)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)
    file_data = db.deferred(db.Column(db.LargeBinary))
    file_mime = db.Column(db.String(100))
    file_size = db.Column(db.Integer)


class ProjectTask(db.Model):
    __tablename__ = 'project_tasks'
    id         = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    title      = db.Column(db.String(255), nullable=False)
    due_date   = db.Column(db.Date)
    completed  = db.Column(db.Boolean, default=False)
    created_by = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    project = db.relationship('Project', backref=db.backref('tasks', lazy=True, cascade='all, delete-orphan', order_by='ProjectTask.due_date'))


# ── Offers ──────────────────────────────────────────────────────────────────
# What somebody has offered on an instruction, and where it has got to. An
# offer belongs to the instruction and to the applicant who made it; the
# property, the landlord and the seller are read from the instruction rather
# than copied on to it.

OFFER_STATUSES = ['Submitted', 'Negotiating', 'Accepted', 'Rejected', 'Withdrawn']

# The ones still worth chasing. A rejected or withdrawn offer stays on the
# record — what was offered and turned down is worth knowing later.
OFFER_LIVE = ('Submitted', 'Negotiating', 'Accepted')

app.jinja_env.globals['OFFER_STATUSES'] = OFFER_STATUSES


class Offer(db.Model):
    """An offer made on an instruction.

    A letting offer and a sale offer are the same record: the amount is a rent
    or a price depending on what the instruction is, and the lease terms are
    simply not filled in on a sale. One table, because an offer is an offer,
    and because the alternative is two of everything — two lists, two statuses,
    two ways of turning one into a transaction.
    """
    __tablename__ = 'offers'
    id         = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    contact_id = db.Column(db.Integer, db.ForeignKey('contacts.id'), nullable=True)

    amount      = db.Column(db.Float)             # rent per annum, or the price
    amount_unit = db.Column(db.String(10), default='pa')   # pa / pcm / sale
    lease_years      = db.Column(db.Float)
    break_clause     = db.Column(db.String(120))
    start_date       = db.Column(db.Date)
    rent_free_months = db.Column(db.Float)
    deposit          = db.Column(db.Float)
    conditions       = db.Column(db.Text)
    received_date    = db.Column(db.Date)
    status           = db.Column(db.String(20), default='Submitted')

    # Set when the offer has been turned into a transaction, so it is only
    # ever done once and the two records point at each other.
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'),
                               nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(100))

    project     = db.relationship('Project', backref=db.backref(
        'offers', lazy=True, cascade='all, delete-orphan'))
    contact     = db.relationship('Contact', backref=db.backref('offers', lazy=True))
    transaction = db.relationship('Transaction', foreign_keys=[transaction_id])

    @property
    def is_letting(self):
        """Whether this is an offer to rent. Read from the instruction, so an
        offer cannot disagree with what is being offered."""
        kind = (self.project.instruction_type if self.project is not None else '') or ''
        return 'to let' in kind.lower()

    @property
    def display_amount(self):
        if not self.amount:
            return '—'
        if not self.is_letting:
            return f'£{self.amount:,.0f}'
        per = {'pcm': 'per month'}.get((self.amount_unit or 'pa').lower(), 'per annum')
        return f'£{self.amount:,.0f} {per}'

    @property
    def rent_pa(self):
        """The offer as a yearly rent, whichever way it was entered."""
        if not self.amount or not self.is_letting:
            return None
        return self.amount * 12 if (self.amount_unit or 'pa').lower() == 'pcm' else self.amount

    @property
    def lease_end(self):
        """When the term would end, from its start and its length."""
        if not self.start_date or not self.lease_years:
            return None
        return self.start_date + timedelta(days=round(float(self.lease_years) * 365.25))

    @property
    def display_term(self):
        if not self.lease_years:
            return '—'
        years = float(self.lease_years)
        whole = int(years)
        if years == whole:
            return f'{whole} year' + ('' if whole == 1 else 's')
        return f'{years:g} years'

    @property
    def landlord_contact(self):
        """Whose property it is. The instruction's client, never re-entered."""
        project = self.project
        if project is None:
            return None
        return project.client_contact if getattr(project, 'client_contact', None) else None


class ProjectApplicant(db.Model):
    __tablename__ = 'project_applicants'
    id          = db.Column(db.Integer, primary_key=True)
    project_id  = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    contact_id  = db.Column(db.Integer, db.ForeignKey('contacts.id'), nullable=False)
    status      = db.Column(db.String(30), default='Active Applicant')
    match_score = db.Column(db.Integer)
    notes       = db.Column(db.Text)
    added_at    = db.Column(db.DateTime, default=datetime.utcnow)
    auto_linked = db.Column(db.Boolean, default=False)

    project = db.relationship('Project', backref=db.backref('applicants', lazy=True, cascade='all, delete-orphan'))
    # An applicant row only means something with its contact, and its contact_id
    # is NOT NULL — without delete-orphan, deleting a contact tried to set that
    # column to NULL and the delete failed with a 500.
    contact = db.relationship('Contact', backref=db.backref(
        'project_links', lazy=True, cascade='all, delete-orphan'))

    __table_args__ = (db.UniqueConstraint('project_id', 'contact_id', name='uq_proj_contact'),)


class ProjectService(db.Model):
    __tablename__ = 'project_services'
    id           = db.Column(db.Integer, primary_key=True)
    project_id   = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    service_type = db.Column(db.String(50), nullable=False)  # Sale, Letting, Rent Review, etc.
    status       = db.Column(db.String(20), default='Active')
    fee_earner   = db.Column(db.String(100))   # kept: what was typed before
    fee_earner_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    fee_percent  = db.Column(db.Float)   # % fee
    fee_fixed    = db.Column(db.Float)   # £ fixed fee
    notes        = db.Column(db.Text)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)

    project = db.relationship('Project', backref=db.backref('services', lazy=True, cascade='all, delete-orphan'))


class ProjectNote(db.Model):
    __tablename__ = 'project_notes'
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    content = db.Column(db.Text, nullable=False)
    author = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    project = db.relationship('Project', backref=db.backref('project_notes', lazy=True, cascade='all, delete-orphan'))


class ProjectPhoto(db.Model):
    __tablename__ = 'project_photos'
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    caption = db.Column(db.String(255))
    url = db.Column(db.String(500))        # external URL or relative path
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)

    project = db.relationship('Project', backref=db.backref('photos', lazy=True, cascade='all, delete-orphan'))


# ── Auth ───────────────────────────────────────────────────────────────────

# What each role may do. Checked on the server for every request — the browser
# is never trusted to decide.
ROLES = {
    'admin':  {'view', 'create', 'edit', 'delete', 'export', 'publish', 'admin'},
    'agent':  {'view', 'create', 'edit', 'export', 'publish'},
    'viewer': {'view'},
}
DEFAULT_ROLE = 'admin'          # the existing single account keeps full access
IDLE_TIMEOUT_MINUTES = int(os.environ.get('IDLE_TIMEOUT_MINUTES', '30'))


class User(UserMixin, db.Model):
    __tablename__ = 'users'
    id            = db.Column(db.Integer, primary_key=True)
    username      = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role          = db.Column(db.String(20), default=DEFAULT_ROLE, nullable=False)
    totp_secret   = db.Column(db.String(64))       # set once MFA is enrolled
    mfa_enabled   = db.Column(db.Boolean, default=False)
    last_login_at = db.Column(db.DateTime)

    # How this person is named on a record. The username is for signing in;
    # this is what a client-facing figure should read.
    full_name     = db.Column(db.String(120))
    email         = db.Column(db.String(255))   # printed on particulars
    # Deliberately not called is_active: Flask-Login reads that name to decide
    # whether somebody may sign in, and a column defaulting to nothing would
    # lock the office out. This only decides who appears in a list.
    active        = db.Column(db.Boolean, default=True, nullable=False)
    can_earn_fees = db.Column(db.Boolean, default=True, nullable=False)

    @property
    def display_name(self):
        """What to show on a record. Never initials."""
        return self.full_name or self.username

    def can(self, action):
        return action in ROLES.get(self.role or DEFAULT_ROLE, set())

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


# ── Diary ────────────────────────────────────────────────────────────────────
# Timed appointments. The rest of the CRM only holds dates (a task's due date, a
# project's next call), so those still appear in the diary as all-day entries —
# this table is what makes an 11:00–11:30 viewing possible.
#
# Times are stored in UTC and shown in Europe/London, so the hour on screen
# stays right either side of the clocks changing.

# The diary's colours are the house palette, so a day in the diary looks like
# the rest of the CRM rather than like a calendar borrowed from elsewhere.
# They stay far enough apart to be told apart at a glance, and every block
# carries its type in words as well, so none of this rests on colour alone.
EVENT_TYPES = {
    'viewing':          ('Viewing',          '#2e2c71'),   # the mark's navy
    'valuation':        ('Valuation',        '#1d6f66'),   # teal
    'landlord_meeting': ('Landlord Meeting', '#3a3785'),
    'tenant_meeting':   ('Tenant Meeting',   '#2e2c71'),
    'buyer_meeting':    ('Buyer Meeting',    '#6b3f6e'),   # plum
    'call':             ('Call',             '#1d6f66'),
    'meeting':          ('Meeting',          '#6b3f6e'),
    'inspection':       ('Inspection',       '#b07213'),   # amber
    'reminder':         ('Reminder',         '#d3402c'),   # the mark's red
    'appointment':      ('Appointment',      '#6b6858'),   # warm grey
}

# Who an appointment is with. A viewing is the one that cannot be written down
# here, because it depends on the instruction: somebody viewing a unit To Let
# is a tenant and somebody viewing one For Sale is a buyer. The rest are
# named by what they are.
APPOINTMENT_SIDES = {
    'valuation':        ('Landlord', 'Seller'),
    'landlord_meeting': ('Landlord',),
    'tenant_meeting':   ('Tenant',),
    'buyer_meeting':    ('Buyer',),
    'inspection':       ('Landlord', 'Tenant'),
}


def appointment_contact_kinds(event_type, project=None):
    """Which kind of contact an appointment of this type is with.

    An empty tuple means it is not a kind of appointment that is with anybody
    in particular — a call, a reminder — so the whole book is offered.
    """
    kind = (event_type or '').strip()
    if kind == 'viewing':
        side = instruction_side(project.instruction_type if project is not None else None)
        return {'tenant': ('Tenant',), 'buyer': ('Buyer',)}.get(side, ('Tenant', 'Buyer'))
    return APPOINTMENT_SIDES.get(kind, ())


def appointment_contact_label(event_type, project=None):
    """What to call the contact box for this kind of appointment."""
    kinds = appointment_contact_kinds(event_type, project)
    if not kinds:
        return 'Contact'
    return ' or '.join(kinds)


def appointment_title(event_type, contact=None, prop=None):
    """The line an appointment reads as in the diary.

    Built from what the appointment is, who it is with and where — never
    typed. Somebody making six viewings in a morning should not be writing
    out six titles, and a title typed by hand is the one thing on the record
    that stops agreeing with it when the appointment moves.

    Viewing – Richard Hockney – 1 Stanley Bridge Studios
    """
    label = EVENT_TYPES.get((event_type or '').strip(),
                            EVENT_TYPES['appointment'])[0]
    parts = [label]
    if contact is not None:
        name = (contact.full_name or '').strip()
        if name:
            parts.append(name)
    if prop is not None:
        # The street address only. The town and postcode are on the record
        # already and would push the useful part off the end of a diary chip.
        where = (prop.address or '').split(',')[0].strip()
        if where:
            parts.append(where)
    return ' – '.join(parts)


def appointment_map_link(location):
    """A link that opens the location in a map, for the confirmation email."""
    where = (location or '').strip()
    if not where:
        return None
    from urllib.parse import quote_plus
    return f'https://www.google.com/maps/search/?api=1&query={quote_plus(where)}'


def _clock(when):
    """Half past two in the afternoon, written the way the office writes it."""
    hour = when.hour % 12 or 12
    suffix = 'am' if when.hour < 12 else 'pm'
    return f'{hour}.{when.minute:02d}{suffix}' if when.minute else f'{hour}{suffix}'


def appointment_email(ev):
    """The confirmation an appointment is worth sending, written out.

    Drafted rather than sent: the page shows it and somebody presses send. The
    address, the date and the time are read from the appointment, and the
    address again from the property behind it, so the note cannot say one
    thing while the diary says another.
    """
    contact = ev.contact
    when = to_london(ev.start_at)
    label = EVENT_TYPES.get(ev.event_type or 'appointment',
                            EVENT_TYPES['appointment'])[0].lower()
    where = (ev.location or '').strip()
    short = where.split(',')[0].strip() or where

    earner = default_fee_earner()
    signed = ((earner.display_name if earner is not None else 'Benjamin Cowan')
              or 'Benjamin Cowan').split(' ')[0]

    greeting = (contact.first_name or '').strip() if contact is not None else ''
    lines = [f'Hi {greeting},' if greeting else 'Hello,', '']
    lines.append(f'Just confirming our {label} at {short} on '
                 f'{when:%A %-d %B} at {_clock(when)}.')
    if where:
        lines += ['', 'The address is:', where]
        link = appointment_map_link(where)
        if link:
            lines += ['', f'Directions: {link}']
    lines += ['', 'I look forward to seeing you there.', '',
              'Kind regards,', signed]

    return {
        'to': (contact.email or '').strip() if contact is not None else '',
        'subject': f'{EVENT_TYPES.get(ev.event_type or "appointment", EVENT_TYPES["appointment"])[0]}'
                   f' — {short} — {when:%a %-d %B}' if short
                   else f'Appointment — {when:%a %-d %B}',
        'body': '\n'.join(lines),
    }


app.jinja_env.globals['appointment_contact_label'] = appointment_contact_label
app.jinja_env.globals['appointment_contact_kinds'] = appointment_contact_kinds
app.jinja_env.globals['appointment_title'] = appointment_title
app.jinja_env.globals['appointment_email'] = appointment_email
app.jinja_env.globals['appointment_map_link'] = appointment_map_link
LONDON = 'Europe/London'


class DiaryEvent(db.Model):
    __tablename__ = 'diary_events'
    id         = db.Column(db.Integer, primary_key=True)
    title      = db.Column(db.String(255), nullable=False)
    start_at   = db.Column(db.DateTime, nullable=False, index=True)   # UTC
    end_at     = db.Column(db.DateTime, nullable=False)               # UTC
    all_day    = db.Column(db.Boolean, default=False)
    event_type = db.Column(db.String(20), default='appointment')
    owner      = db.Column(db.String(100))
    # Kept in step with the linked property on save, so older records and any
    # external copy still read sensibly; the property link is what counts.
    location   = db.Column(db.String(255))
    notes      = db.Column(db.Text)

    # What the appointment is about — any of these may be set.
    contact_id     = db.Column(db.Integer, db.ForeignKey('contacts.id'), nullable=True)
    property_id    = db.Column(db.Integer, db.ForeignKey('properties.id'), nullable=True)
    project_id     = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=True)
    enquiry_id     = db.Column(db.Integer, db.ForeignKey('enquiries.id'), nullable=True)
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'), nullable=True)

    # Kept for the Outlook sync that comes next; unused until then.
    ms_event_id = db.Column(db.String(255), unique=True, nullable=True)
    ms_etag     = db.Column(db.String(255))
    synced_at   = db.Column(db.DateTime)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(100))

    contact     = db.relationship('Contact', backref=db.backref('diary_events', lazy=True))
    linked_prop = db.relationship('Property', backref=db.backref('diary_events', lazy=True))
    project     = db.relationship('Project', backref=db.backref('diary_events', lazy=True))

    @property
    def type_label(self):
        return EVENT_TYPES.get(self.event_type or 'appointment', ('Appointment', '#5b6675'))[0]

    @property
    def colour(self):
        return EVENT_TYPES.get(self.event_type or 'appointment', ('Appointment', '#5b6675'))[1]

    @property
    def from_outlook(self):
        """Whether this appointment exists in the Outlook calendar as well."""
        return bool(self.ms_event_id)

    @property
    def from_outlook_only(self):
        """Made in Outlook rather than here.

        Those are pulled in and shown, but the CRM is not their home: it does
        not push changes back, and its own appointments are never overwritten
        by a pull.
        """
        return bool(self.ms_event_id) and self.created_by == 'Outlook'

    @property
    def place(self):
        """Where the appointment is: the linked property's current address.

        Read through the relationship rather than from the stored text, so
        correcting an address on the property record corrects every appointment
        at it without touching them.
        """
        if self.linked_prop:
            return property_address(self.linked_prop)
        return self.location or ''


def property_address(prop):
    """A property's address and postcode as one line."""
    if prop is None:
        return ''
    return ', '.join(b for b in (prop.address, prop.postcode) if b)


def outlook_location(ev):
    """What the Outlook sync will send as the event location."""
    return ev.place


def london_tz():
    from zoneinfo import ZoneInfo
    return ZoneInfo(LONDON)


def to_london(dt):
    """A stored UTC time as London wall-clock time."""
    from datetime import timezone
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(london_tz())


def from_london(dt_naive):
    """A London wall-clock time as UTC, for storing."""
    from datetime import timezone
    if dt_naive is None:
        return None
    return dt_naive.replace(tzinfo=london_tz()).astimezone(timezone.utc).replace(tzinfo=None)


def _migrate_diary_tables():
    """diary_events is created by create_all; nothing existing is altered."""
    with app.app_context():
        db.create_all()


class AuditLog(db.Model):
    """Who did what, to which record, and when.

    Written on the server for every create, edit, delete, export, publish and
    confidential-file download, so the trail cannot be avoided by editing a
    request in the browser.
    """
    __tablename__ = 'audit_log'
    id          = db.Column(db.Integer, primary_key=True)
    at          = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    username    = db.Column(db.String(80))
    action      = db.Column(db.String(30))          # view / create / edit / delete / export / publish / login…
    entity      = db.Column(db.String(60))          # Contact, Project, Document…
    entity_id   = db.Column(db.String(40))
    detail      = db.Column(db.Text)
    ip          = db.Column(db.String(60))
    endpoint    = db.Column(db.String(120))


def audit(action, entity=None, entity_id=None, detail=None):
    """Record an action. Never records field values — only what was touched."""
    try:
        db.session.add(AuditLog(
            username=getattr(current_user, 'username', None) or 'anonymous',
            action=action, entity=entity,
            entity_id=str(entity_id) if entity_id is not None else None,
            detail=(detail or '')[:500] or None,
            ip=_login_key(), endpoint=request.endpoint,
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Could not write the audit log')


def requires(action):
    """Refuse the request unless the signed-in user's role allows this action."""
    from functools import wraps

    def wrapper(fn):
        @wraps(fn)
        def guarded(*a, **kw):
            if not current_user.is_authenticated or not current_user.can(action):
                audit('denied', entity=request.endpoint, detail=f'role={getattr(current_user, "role", None)}')
                abort(403, description='Your account does not have permission to do that.')
            return fn(*a, **kw)
        return guarded
    return wrapper


def property_photographs(prop):
    """Every photograph of a property, in the order they are marketed in.

    A property's photographs live on its listings, so this gathers them across
    all of them and keeps the order each listing was arranged in — the first is
    the one that leads the property everywhere.
    """
    if prop is None:
        return []
    photos = []
    for listing in getattr(prop, 'unit_listings', []) or []:
        photos.extend(sorted(listing.photos or [],
                             key=lambda p: (p.sort_order or 0, p.id)))
    return photos


def gallery_photos(photos):
    """Photographs as the gallery needs them: a full view, a thumbnail, a caption.

    The images are asked for at the size they are shown at, so opening the
    gallery does not pull a full-resolution photograph for a thumbnail.
    """
    return [{
        'id': p.id,
        'src': url_for('listing_photo_image', id=p.id, w=1400),
        'thumb': url_for('listing_photo_image', id=p.id, w=200),
        'caption': p.caption or '',
    } for p in photos]


def contact_label(contact):
    """A person's name, with their company after it where they have one.

    "Jane Smith (Example Holdings Ltd)", or just "Jane Smith". The company is
    read from the person's own record, so it follows a rename rather than
    going stale, and somebody with no company shows no empty brackets.
    """
    if contact is None:
        return ''
    name = contact.full_name
    company = contact.organisation.name if contact.organisation else None
    return f'{name} ({company})' if company else name


def fee_earners():
    """Everyone who may be assigned work, in the order they should be offered.

    Only active accounts allowed to carry a fee. A viewer cannot be a fee
    earner because they cannot act on anything.
    """
    return (User.query
            .filter(User.active.is_(True), User.can_earn_fees.is_(True))
            .filter(User.role != 'viewer')
            .order_by(User.full_name, User.username).all())


def default_fee_earner():
    """The one to preselect on a new record, when there is only one to choose."""
    people = fee_earners()
    return people[0] if len(people) == 1 else None


def fee_earner_name(user_id, fallback=None):
    """A fee earner's name for display, falling back to whatever was recorded."""
    if user_id:
        user = User.query.get(user_id)
        if user:
            return user.display_name
    return fallback or None


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


# Public endpoints: website API + login page itself
# listing_photo_image must be public so the website can display gallery photos
# (the <img> requests are unauthenticated, just like /api/listings).
_PUBLIC_ENDPOINTS = {'login', 'login_verify', 'logout', 'static', 'api_enquiry', 'api_listings', 'listing_photo_image',
                     'listing_brochure_download', 'listing_floorplan_download',
                     'health'}




# ── Address normalisation ─────────────────────────────────────────────────────
def _normalise_address(addr, unit=None):
    addr = ' '.join((addr or '').split()).strip()
    if unit:
        unit = unit.strip()
        if unit and not addr.lower().startswith(unit.lower()):
            addr = f"{unit}, {addr}"
    return addr


def _find_or_create_property(form):
    addr = _normalise_address((form.get('address') or '').strip())
    pc   = (form.get('postcode') or '').strip().upper()
    existing = Property.query.filter(
        db.func.lower(Property.address) == addr.lower(),
        db.func.upper(Property.postcode) == pc
    ).first()
    if existing:
        return existing
    p = Property(
        address=addr, postcode=pc,
        property_type=form.get('property_type') or None,
        size=float(form['size']) if form.get('size') else None,
        measurement_type=form.get('measurement_type') or None,
        residential_use=form.get('residential_use') or None,
    )
    db.session.add(p)
    db.session.flush()
    return p

@app.before_request
def require_login():
    if request.endpoint in _PUBLIC_ENDPOINTS:
        return
    if not current_user.is_authenticated:
        return redirect(url_for('login', next=request.full_path if request.query_string else request.path))

    # Idle timeout: a session left open is closed by the server, not by the
    # browser, so it cannot be kept alive by editing anything client-side.
    # time.time() throughout: datetime.utcnow().timestamp() re-reads a naive UTC
    # value as local time, which on a machine that is not on UTC makes the gap
    # come out an hour wrong and the timeout never fire.
    import time as _time
    now = _time.time()
    last = session.get('_seen')
    if last and (now - last) > IDLE_TIMEOUT_MINUTES * 60:
        audit('session-expired', entity='User', entity_id=getattr(current_user, 'id', None))
        logout_user()
        session.clear()
        flash('You were signed out after a period of inactivity.', 'info')
        return redirect(url_for('login'))
    session['_seen'] = now
    session.permanent = True
    # The starting password is published in this repository, so nothing else in
    # the database opens until it has been replaced.
    if request.endpoint not in ('change_password', 'logout') and \
            current_user.check_password(DEFAULT_PASSWORD):
        return redirect(url_for('change_password'))
    # When the deployment requires it, nothing opens until two-step sign-in is on.
    if MFA_REQUIRED and not current_user.mfa_enabled and \
            request.endpoint not in ('account_mfa', 'change_password', 'logout'):
        return redirect(url_for('account_mfa'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        wait = _login_blocked()
        if wait:
            flash(f'Too many failed attempts. Try again in {wait} minute(s).', 'danger')
            return render_template('login.html'), 429
        username = request.form.get('username', '').strip().lower()
        password = request.form.get('password', '')
        user = User.query.filter_by(username=username).first()
        if user and user.check_password(password):
            if user.mfa_enabled and user.totp_secret:
                # Password alone is not enough: park the id and ask for a code.
                session['_mfa_user'] = user.id
                return redirect(url_for('login_verify'))
            _login_succeeded()
            login_user(user, remember=True)
            user.last_login_at = datetime.utcnow()
            db.session.commit()
            audit('login', entity='User', entity_id=user.id)
            next_page = request.args.get('next', '')
            # Only ever bounce to a path on this site — never an absolute or
            # protocol-relative URL supplied by whoever sent the link.
            if next_page.startswith('/') and not next_page.startswith('//'):
                return redirect(next_page)
            return redirect(url_for('dashboard'))
        _login_failed()
        audit('login-failed', entity='User', detail=username[:60])
        flash('Incorrect username or password.', 'danger')
    return render_template('login.html')


# ── Multi-factor authentication ──────────────────────────────────────────────
# Time-based one-time codes (the standard used by Google Authenticator, Authy,
# 1Password and so on), implemented on the standard library so no extra
# dependency is introduced. The secret is stored per user; codes are checked on
# the server and a used code cannot be replayed within its window.

MFA_REQUIRED = os.environ.get('MFA_REQUIRED', '').lower() in ('1', 'true', 'yes')


def _b32_secret():
    import base64, secrets as _s
    return base64.b32encode(_s.token_bytes(20)).decode().rstrip('=')


def totp_code(secret, when=None, step=30):
    """The expected code for a secret at a point in time."""
    import base64, hmac, hashlib, struct, time
    key = base64.b32decode(secret + '=' * (-len(secret) % 8), casefold=True)
    counter = int((when or time.time()) // step)
    digest = hmac.new(key, struct.pack('>Q', counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f'{value % 1000000:06d}'


def totp_valid(secret, code, drift=1):
    """True if the code matches, allowing for a little clock drift."""
    import hmac as _h, time
    code = (code or '').strip().replace(' ', '')
    if not secret or not code.isdigit():
        return False
    now = time.time()
    return any(_h.compare_digest(totp_code(secret, now + offset * 30), code)
               for offset in range(-drift, drift + 1))


def totp_uri(user, secret):
    """The otpauth:// string an authenticator app scans or accepts as text."""
    from urllib.parse import quote
    return (f'otpauth://totp/Cowan%20%26%20Rutter:{quote(user.username)}'
            f'?secret={secret}&issuer=Cowan%20%26%20Rutter&digits=6&period=30')


@app.route('/account/mfa', methods=['GET', 'POST'])
def account_mfa():
    """Turn on two-step sign-in for the signed-in account."""
    user = current_user
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'disable' and user.mfa_enabled:
            if not user.check_password(request.form.get('password', '')):
                flash('Password not correct — two-step sign-in is unchanged.', 'danger')
            else:
                user.mfa_enabled = False
                user.totp_secret = None
                db.session.commit()
                audit('mfa-disabled', entity='User', entity_id=user.id)
                flash('Two-step sign-in turned off.', 'info')
            return redirect(url_for('account_mfa'))

        secret = session.get('_mfa_pending')
        if secret and totp_valid(secret, request.form.get('code')):
            user.totp_secret = secret
            user.mfa_enabled = True
            session.pop('_mfa_pending', None)
            db.session.commit()
            audit('mfa-enabled', entity='User', entity_id=user.id)
            flash('Two-step sign-in is on. You will be asked for a code at each sign-in.', 'success')
            return redirect(url_for('dashboard'))
        flash('That code was not right. Check the app and try again.', 'danger')

    secret = None
    if not user.mfa_enabled:
        secret = session.get('_mfa_pending') or _b32_secret()
        session['_mfa_pending'] = secret
    return render_template('account_mfa.html', secret=secret,
                           uri=totp_uri(user, secret) if secret else None,
                           mfa_required=MFA_REQUIRED)


@app.route('/login/verify', methods=['GET', 'POST'])
def login_verify():
    """Second step of signing in: the six-digit code."""
    pending = session.get('_mfa_user')
    if not pending:
        return redirect(url_for('login'))
    user = db.session.get(User, pending)
    if not user:
        session.pop('_mfa_user', None)
        return redirect(url_for('login'))
    if request.method == 'POST':
        if _login_blocked():
            flash('Too many attempts. Try again shortly.', 'danger')
            return render_template('login_verify.html'), 429
        if totp_valid(user.totp_secret, request.form.get('code')):
            session.pop('_mfa_user', None)
            _login_succeeded()
            login_user(user, remember=True)
            user.last_login_at = datetime.utcnow()
            db.session.commit()
            audit('login', entity='User', entity_id=user.id, detail='with two-step code')
            return redirect(url_for('dashboard'))
        _login_failed()
        audit('mfa-failed', entity='User', entity_id=user.id)
        flash('That code was not right.', 'danger')
    return render_template('login_verify.html')


@app.route('/account/password', methods=['GET', 'POST'])
def change_password():
    """Set a new password for the signed-in user."""
    if request.method == 'POST':
        current = request.form.get('current_password', '')
        new = request.form.get('new_password', '')
        confirm = request.form.get('confirm_password', '')
        if not current_user.check_password(current):
            flash('Your current password is not correct.', 'danger')
        elif len(new) < 12:
            flash('Please choose a password of at least 12 characters.', 'danger')
        elif new != confirm:
            flash('The two new passwords do not match.', 'danger')
        elif new == DEFAULT_PASSWORD:
            flash('That is the published default password. Please choose another.', 'danger')
        else:
            current_user.password_hash = generate_password_hash(new)
            db.session.commit()
            flash('Password changed. Use the new password from now on.', 'success')
            return redirect(url_for('dashboard'))
    return render_template('change_password.html',
                           using_default=current_user.check_password(DEFAULT_PASSWORD))


@app.route('/logout', methods=['POST'])
def logout():
    logout_user()
    return redirect(url_for('login'))


# ── Properties ─────────────────────────────────────────────────────────────

def _available_listings(instruction_type):
    """Live listings for an instruction type that are still available.

    Drives the To Let / For Sale panels on the organiser. Reads the existing
    fields — no new columns — so what is shown always matches the project and
    listing records themselves.
    """
    # Availability is filtered in Python rather than in SQL because it is a
    # question about the listing's transaction, not about a column. A unit
    # whose deal has completed is not on the market whatever its own status
    # field still says.
    rows = (Listing.query
            .join(Project, Listing.project_id == Project.id)
            .filter(Project.instruction_type == instruction_type,
                    Project.status == 'Active')
            .order_by(Listing.id.desc())
            .all())
    return [l for l in rows if l.is_available]


def _projects_of_type(instruction_type, limit=25):
    """Active projects on a given instruction type, newest first.

    Read straight from the projects, not from their listings: an instruction
    such as a market appraisal has no website listing behind it. Because it is
    a live query, a project appears here the moment its type is set and drops
    out the moment it is changed.
    """
    return (Project.query
            .filter(Project.instruction_type == instruction_type,
                    Project.status == 'Active')
            .order_by(Project.created_at.desc())
            .limit(limit).all())


def _diary_items(limit_days=60):
    """Everything with a date attached, from the records that already hold them."""
    today = date.today()
    items = []
    for t in ProjectTask.query.filter(ProjectTask.due_date.isnot(None),
                                      ProjectTask.completed.is_(False)).all():
        items.append({'on': t.due_date, 'kind': 'Task', 'what': t.title,
                      'who': t.created_by, 'url': url_for('project_detail', id=t.project_id)})
    for p in Project.query.filter(Project.next_call.isnot(None)).all():
        items.append({'on': p.next_call, 'kind': 'Call', 'what': f'Call on {p.name}',
                      'who': p.fee_earner, 'url': url_for('project_detail', id=p.id)})
    for c in Contact.query.filter(Contact.next_follow_up.isnot(None)).all():
        items.append({'on': c.next_follow_up, 'kind': 'Follow-up', 'what': c.full_name,
                      'who': c.assigned_agent, 'url': url_for('contact_detail', id=c.id)})
    for e in Enquiry.query.filter(Enquiry.next_follow_up.isnot(None),
                                  Enquiry.status == 'Open').all():
        items.append({'on': e.next_follow_up, 'kind': 'Enquiry', 'what': e.subject,
                      'who': e.fee_earner, 'url': url_for('enquiry_detail', id=e.id)})
    items.sort(key=lambda i: i['on'])
    return items


# ── Diary: views and editing ─────────────────────────────────────────────────

def _range_for(view, anchor):
    """The window a view covers, as London dates."""
    from datetime import timedelta as _td
    if view == 'day':
        return anchor, anchor
    if view == 'month':
        import calendar as _cal
        first = anchor.replace(day=1)
        start = first - _td(days=first.weekday())               # grid starts Monday
        last = anchor.replace(day=_cal.monthrange(anchor.year, anchor.month)[1])
        end = last + _td(days=(6 - last.weekday()))
        return start, end
    start = anchor - _td(days=anchor.weekday())                 # week: Mon–Sun
    return start, start + _td(days=6)


def _events_between(start_date, end_date, types=None, owner=None):
    """Timed appointments in the window, plus the CRM's own date-only items."""
    from datetime import datetime as _dt, time as _time
    lo = from_london(_dt.combine(start_date, _time.min))
    hi = from_london(_dt.combine(end_date, _time.max))
    q = DiaryEvent.query.filter(DiaryEvent.start_at <= hi, DiaryEvent.end_at >= lo)
    if types:
        q = q.filter(DiaryEvent.event_type.in_(types))
    if owner:
        q = q.filter(DiaryEvent.owner == owner)
    events = []
    for e in q.order_by(DiaryEvent.start_at).all():
        s, t = to_london(e.start_at), to_london(e.end_at)
        events.append({
            'id': e.id, 'title': e.title, 'type': e.event_type or 'appointment',
            'type_label': e.type_label, 'colour': e.colour, 'owner': e.owner,
            'location': e.place, 'all_day': bool(e.all_day),
            'property_id': e.property_id,
            'date': s.date().isoformat(), 'start': s.strftime('%H:%M'), 'end': t.strftime('%H:%M'),
            'start_min': s.hour * 60 + s.minute, 'end_min': t.hour * 60 + t.minute,
            'outlook': e.from_outlook, 'url': url_for('diary_event', id=e.id),
        })
    # The date-only reminders the CRM already held, shown across the top.
    for i in _diary_items():
        if start_date <= i['on'] <= end_date:
            events.append({
                'id': None, 'title': i['what'], 'type': 'reminder', 'type_label': i['kind'],
                'colour': EVENT_TYPES['reminder'][1], 'owner': i['who'], 'location': None,
                'all_day': True, 'date': i['on'].isoformat(), 'start': '', 'end': '',
                'start_min': 0, 'end_min': 0, 'outlook': False, 'url': i['url'],
            })
    return events


@app.route('/diary')
def diary():
    from datetime import datetime as _dt
    view = request.args.get('view', 'week')
    if view not in ('day', 'week', 'month'):
        view = 'week'
    try:
        anchor = _dt.strptime(request.args.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        anchor = to_london(datetime.utcnow()).date()

    types = [t for t in request.args.getlist('type') if t in EVENT_TYPES]
    owner = request.args.get('owner') or None
    start, end = _range_for(view, anchor)
    events = _events_between(start, end, types or None, owner)

    now_london = to_london(datetime.utcnow())
    owners = sorted({o[0] for o in db.session.query(DiaryEvent.owner).distinct() if o[0]})
    properties = Property.query.order_by(Property.address).all()
    return render_template('diary.html', properties=properties,
                           contacts=Contact.query.order_by(Contact.last_name,
                                                           Contact.first_name).all(),
                           projects=Project.query.order_by(Project.name).all(),
                           view=view, anchor=anchor, start=start, end=end,
                           events=events, event_types=EVENT_TYPES,
                           selected_types=types, owner=owner, owners=owners,
                           today=now_london.date(),
                           now_minutes=now_london.hour * 60 + now_london.minute,
                           outlook_connected=ms_graph.is_configured())


@app.route('/diary/event/new', methods=['POST'])
@requires('create')
def diary_event_new():
    from datetime import datetime as _dt
    try:
        start = _dt.strptime(request.form['start'], '%Y-%m-%dT%H:%M')
        end = _dt.strptime(request.form['end'], '%Y-%m-%dT%H:%M')
    except (KeyError, ValueError):
        flash('That appointment needs a start and end time.', 'warning')
        return _back_to('diary')
    if end <= start:
        flash('The end time must be after the start time.', 'warning')
        return _back_to('diary')
    # Every appointment belongs to a property. Checked here, not only in the
    # form, so it cannot be skipped by editing the request.
    prop = Property.query.get(_fint(request.form.get('property_id')) or 0)
    if prop is None:
        flash('Choose the property this appointment is at.', 'warning')
        return _back_to('diary')

    kind = (request.form.get('event_type')
            if request.form.get('event_type') in EVENT_TYPES else 'appointment')
    contact = Contact.query.get(_fint(request.form.get('contact_id')) or 0)

    ev = DiaryEvent(
        # Never typed: built from what the appointment is, who it is with and
        # where, so six viewings in a morning are not six titles to write.
        title=appointment_title(kind, contact, prop),
        start_at=from_london(start), end_at=from_london(end),
        event_type=kind,
        owner=(request.form.get('owner') or getattr(current_user, 'username', None)),
        notes=_ftext(request.form.get('notes')),
        contact_id=contact.id if contact is not None else None,
        property_id=prop.id,
        project_id=_fint(request.form.get('project_id')),
        enquiry_id=_fint(request.form.get('enquiry_id')),
        created_by=getattr(current_user, 'username', None),
    )
    # The property's address unless somebody has said otherwise — a viewing is
    # at the property, but a meeting about it may be anywhere.
    ev.location = _ftext(request.form.get('location')) or property_address(prop)
    db.session.add(ev)
    db.session.commit()
    audit('create', entity='DiaryEvent', entity_id=ev.id, detail=ev.event_type)
    ok, note = ms_sync.push_event(app, db, ev)
    flash('Appointment added.' + (' ' + note if ok else ''), 'success')
    return _back_to('diary')


@app.route('/diary/event/<int:id>', methods=['GET', 'POST'])
def diary_event(id):
    from datetime import datetime as _dt
    ev = DiaryEvent.query.get_or_404(id)
    if request.method == 'POST':
        if not current_user.can('edit'):
            abort(403)
        for field in ('notes', 'owner'):
            if field in request.form:
                setattr(ev, field, _ftext(request.form.get(field)))
        # The property is required on save, including for appointments made
        # before this rule existed.
        if 'property_id' in request.form:
            prop = Property.query.get(_fint(request.form.get('property_id')) or 0)
            if prop is None:
                flash('Choose the property this appointment is at.', 'warning')
                return redirect(url_for('diary_event', id=ev.id))
            ev.property_id = prop.id
        elif ev.property_id is None:
            flash('Choose the property this appointment is at.', 'warning')
            return redirect(url_for('diary_event', id=ev.id))
        if request.form.get('event_type') in EVENT_TYPES:
            ev.event_type = request.form['event_type']
        for field in ('contact_id', 'project_id', 'enquiry_id'):
            if field in request.form:
                setattr(ev, field, _fint(request.form.get(field)))
        try:
            if request.form.get('start'):
                ev.start_at = from_london(_dt.strptime(request.form['start'], '%Y-%m-%dT%H:%M'))
            if request.form.get('end'):
                ev.end_at = from_london(_dt.strptime(request.form['end'], '%Y-%m-%dT%H:%M'))
        except ValueError:
            flash('That start or end time was not understood.', 'warning')
            return redirect(url_for('diary_event', id=ev.id))
        if ev.end_at <= ev.start_at:
            flash('The end time must be after the start time.', 'warning')
            return redirect(url_for('diary_event', id=ev.id))
        # The location is the property's address unless somebody has typed
        # another, and the title follows the type, the contact and the
        # property so it never disagrees with the appointment it names.
        prop = Property.query.get(ev.property_id) if ev.property_id else None
        if 'location' in request.form:
            ev.location = _ftext(request.form.get('location')) or property_address(prop)
        elif not ev.location:
            ev.location = property_address(prop)
        ev.title = appointment_title(ev.event_type, ev.contact, prop)
        db.session.commit()
        audit('edit', entity='DiaryEvent', entity_id=ev.id)
        ms_sync.push_event(app, db, ev)      # keep Outlook in step
        flash('Appointment updated.', 'success')
        return _back_to('diary')
    return render_template('diary_event.html', ev=ev, event_types=EVENT_TYPES,
                           start_local=to_london(ev.start_at), end_local=to_london(ev.end_at),
                           contacts=Contact.query.order_by(Contact.last_name).all(),
                           properties=Property.query.order_by(Property.address).all(),
                           projects=Project.query.order_by(Project.name).all())


@app.route('/diary/event/<int:id>/move', methods=['POST'])
@requires('edit')
def diary_event_move(id):
    """Dragged to a new time, or resized. Sent by the calendar as JSON."""
    from datetime import datetime as _dt
    ev = DiaryEvent.query.get_or_404(id)
    data = request.get_json(silent=True) or request.form
    try:
        start = _dt.strptime(data['start'], '%Y-%m-%dT%H:%M')
        end = _dt.strptime(data['end'], '%Y-%m-%dT%H:%M')
    except (KeyError, TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'A start and end time are needed.'}), 400
    if end <= start:
        return jsonify({'ok': False, 'error': 'The end must be after the start.'}), 400
    ev.start_at, ev.end_at = from_london(start), from_london(end)
    db.session.commit()
    audit('edit', entity='DiaryEvent', entity_id=ev.id, detail='moved or resized')
    ms_sync.push_event(app, db, ev)          # keep Outlook in step
    return jsonify({'ok': True, 'start': data['start'], 'end': data['end']})


@app.route('/diary/event/<int:id>/email', methods=['POST'])
@requires('edit')
def diary_event_email(id):
    """Send the contact the confirmation drafted on the appointment.

    What is sent is what the page showed, so nothing is composed behind
    somebody's back, and the note goes on the contact's journal afterwards —
    the CRM should be able to say what was sent and when.
    """
    from email_sync import send_email, check_configured
    ev = DiaryEvent.query.get_or_404(id)
    back = redirect(url_for('diary_event', id=ev.id))

    if not check_configured():
        flash('Email is not set up yet — add the Microsoft details on the '
              'Microsoft 365 page and this will send.', 'warning')
        return back

    to_addr = (request.form.get('to_address') or '').strip()
    subject = (request.form.get('subject') or '').strip()
    body    = (request.form.get('body') or '').strip()
    if not to_addr:
        flash('That contact has no email address on their record, so there is '
              'nowhere to send this.', 'warning')
        return back
    if not subject or not body:
        flash('The message needs a subject and something to say.', 'warning')
        return back

    try:
        send_email(to_addr, subject, f"<p>{'<br>'.join(body.splitlines())}</p>")
    except Exception as ex:
        app.logger.error('Appointment email failed for %s: %s', ev.id, ex)
        flash(f'The email did not send: {ex}', 'error')
        return back

    # Recorded against the contact, so the journal shows what they were told.
    if ev.contact_id:
        db.session.add(ContactActivity(
            contact_id=ev.contact_id, kind='email',
            body=f'{subject}\n\n{body}',
            author=getattr(current_user, 'username', None)))
        contact = Contact.query.get(ev.contact_id)
        if contact is not None:
            contact.last_contact_date = date.today()
        db.session.commit()
    audit('email', entity='DiaryEvent', entity_id=ev.id, detail=to_addr)
    flash(f'Confirmation sent to {to_addr}.', 'success')
    return back


@app.route('/diary/event/<int:id>/delete', methods=['POST'])
@requires('delete')
def diary_event_delete(id):
    ev = DiaryEvent.query.get_or_404(id)
    # Take it out of Outlook first, while the id is still on the record.
    ms_sync.remove_event(app, db, ev)
    return delete_record(ev, 'Appointment', 'diary')


# Where a deal is between agreeing terms and completing. Everything before
# Terms Agreed is still being negotiated; everything after Completed is a
# billing matter, which the Transactions page already tracks.
PROGRESSION_STAGES = ['Terms Agreed', 'Solicitors Instructed']


def progression_deals(limit=None):
    """Sales and lettings in the run-up to completion, most urgent first.

    Ordered by when they next need chasing: anything overdue, then by date,
    then the ones with no date set at all — because a deal nobody has put a
    date against is the one that goes quiet.
    """
    deals = (Transaction.query
             .filter(Transaction.status.in_(PROGRESSION_STAGES))
             .all())
    today = date.today()

    def urgency(t):
        if t.next_call is None:
            return (2, date.max)          # no date set — after the dated ones
        return (0 if t.next_call <= today else 1, t.next_call)

    deals.sort(key=urgency)
    return deals[:limit] if limit else deals


def progression_summary():
    """A count per stage, and how many are overdue a call."""
    today = date.today()
    deals = progression_deals()
    return {
        'deals': deals,
        'total': len(deals),
        'by_stage': {stage: sum(1 for d in deals if d.status == stage)
                     for stage in PROGRESSION_STAGES},
        'overdue': sum(1 for d in deals if d.next_call and d.next_call < today),
        'due_today': sum(1 for d in deals if d.next_call == today),
        'unscheduled': sum(1 for d in deals if not d.next_call),
    }


app.jinja_env.globals['PROGRESSION_STAGES'] = PROGRESSION_STAGES


def _month_bounds(when=None):
    """This month and last month, as UTC windows over London dates.

    Records are stamped in UTC. A month "runs" in London, so the boundaries are
    worked out there and converted back, or everything logged late on the last
    evening of a month lands in the wrong one.
    """
    today = to_london(when or datetime.utcnow()).date()
    this_start = today.replace(day=1)
    last_start = (this_start - timedelta(days=1)).replace(day=1)
    return (from_london(datetime.combine(last_start, datetime.min.time())),
            from_london(datetime.combine(this_start, datetime.min.time())),
            from_london(datetime.combine(today + timedelta(days=1), datetime.min.time())))


def _month_on_month(model, column=None):
    """How many were created this month against last, from the real records.

    Returns None when there is nothing to compare against — no records last
    month means any number this month is an increase from nothing, and "↑ 100%"
    off a base of zero tells nobody anything. Better to say how many and stop.
    """
    column = column or getattr(model, 'created_at', None)
    if column is None:
        return None
    last_start, this_start, tomorrow = _month_bounds()
    try:
        this_month = model.query.filter(column >= this_start, column < tomorrow).count()
        last_month = model.query.filter(column >= last_start, column < this_start).count()
    except Exception:
        return None
    out = {'this_month': this_month, 'last_month': last_month, 'pct': None, 'dir': None}
    if last_month:
        change = (this_month - last_month) / last_month * 100
        out['pct'] = abs(round(change))
        out['dir'] = 'up' if change > 0 else 'down' if change < 0 else 'level'
    return out


@app.route('/')
def dashboard():
    prop_count = Property.query.count()
    trans_count = Transaction.query.count()
    proj_count = Project.query.count()
    contacts = Contact.query.order_by(Contact.created_at.desc()).limit(20).all()
    today = date.today()
    progression = progression_summary()

    # Today's diary, in London time. An appointment is shown if any part of it
    # falls today, so something running from yesterday evening still appears.
    day_start = from_london(datetime.combine(to_london(datetime.utcnow()).date(),
                                             datetime.min.time()))
    day_end = day_start + timedelta(days=1)
    todays_diary = []
    for ev in (DiaryEvent.query
               .filter(DiaryEvent.start_at < day_end, DiaryEvent.end_at > day_start)
               .order_by(DiaryEvent.all_day.desc(), DiaryEvent.start_at)
               .limit(30).all()):
        start, end = to_london(ev.start_at), to_london(ev.end_at)
        todays_diary.append({
            'id': ev.id,
            'title': ev.title or 'Appointment',
            'when': 'All day' if ev.all_day else
                    f"{start.strftime('%H:%M')}–{end.strftime('%H:%M')}",
            'place': ev.location,
            'owner': ev.owner,
            'kind': ev.event_type,
            'from_outlook': getattr(ev, 'from_outlook_only', False),
            'past': (not ev.all_day) and end < to_london(datetime.utcnow()),
        })

    # The dashboard's diary is the diary page, scaled down: the same builder,
    # for today only, so an appointment moved on one is moved on the other.
    day_view = to_london(datetime.utcnow()).date()
    mini_events = [e for e in _events_between(day_view, day_view) if not e['all_day']]
    mini_allday = [e for e in _events_between(day_view, day_view) if e['all_day']]
    # The window shown. Normally the working day, widened when something falls
    # outside it so nothing is hidden by the frame.
    mini_from, mini_to = 8 * 60, 19 * 60
    for e in mini_events:
        mini_from = min(mini_from, (e['start_min'] // 60) * 60)
        mini_to = max(mini_to, -(-e['end_min'] // 60) * 60)
    mini_from, mini_to = max(0, mini_from), min(24 * 60, max(mini_to, mini_from + 60))
    now_london = to_london(datetime.utcnow())

    to_let = _available_listings(INSTRUCTION_TO_LET)
    for_sale = _available_listings(INSTRUCTION_FOR_SALE)
    appraisals = _projects_of_type(INSTRUCTION_APPRAISAL)
    # Landlords and clients with a call due — the third column of the organiser.
    landlords_to_call = (Contact.query
                         .filter(Contact.contact_type.in_(['Landlord', 'Client']),
                                 Contact.status.notin_(ARCHIVED_STATUSES))
                         .order_by(Contact.next_follow_up.is_(None), Contact.next_follow_up)
                         .limit(25).all())
    diary_items = _diary_items()[:12]

    # Recent transactions, narrowed by stage or payment position if asked.
    # Both are read from the transaction itself, so the Organiser can never
    # disagree with the Transactions page.
    tx_stage = (request.args.get('tx_stage') or '').strip()
    tx_payment = (request.args.get('tx_payment') or '').strip()
    recent_transactions = Transaction.query.order_by(
        Transaction.created_at.desc()).limit(60).all()
    if tx_stage in TRANSACTION_STAGES or tx_stage in TRANSACTION_EXCLUDED:
        recent_transactions = [t for t in recent_transactions if t.stage == tx_stage]
    if tx_payment in PAYMENT_STATES:
        recent_transactions = [t for t in recent_transactions
                               if t.shows_payment_state and t.payment_state == tx_payment]
    recent_transactions = recent_transactions[:10]
    enq_count = Enquiry.query.filter(Enquiry.status == 'Open').count()
    contact_count = Contact.query.count()

    # Month on month, from the records themselves. Only where it means
    # something: open enquiries is a snapshot of what is outstanding right now,
    # so a percentage against last month's snapshot would compare two different
    # questions. That card gets a count of what came in instead.
    kpi_trend = {
        'transactions': _month_on_month(Transaction),
        'properties': _month_on_month(Property),
        'projects': _month_on_month(Project),
    }
    enq_this_month = None
    _, this_start, tomorrow = _month_bounds()
    try:
        enq_this_month = Enquiry.query.filter(Enquiry.created_at >= this_start,
                                              Enquiry.created_at < tomorrow).count()
    except Exception:
        enq_this_month = None

    return render_template('dashboard.html',
                           progression=progression,
                           todays_diary=todays_diary,
                           to_let=to_let, for_sale=for_sale, appraisals=appraisals,
                           landlords_to_call=landlords_to_call, diary_items=diary_items,
                           prop_count=prop_count,
                           trans_count=trans_count,
                           proj_count=proj_count,
                           contact_count=contact_count,
                           enq_count=enq_count,
                           contacts=contacts,
                           recent_transactions=recent_transactions,
                           tx_stage=tx_stage, tx_payment=tx_payment,
                           kpi_trend=kpi_trend, enq_this_month=enq_this_month,
                           mini_events=mini_events, mini_allday=mini_allday,
                           mini_from=mini_from, mini_to=mini_to,
                           now_minutes=now_london.hour * 60 + now_london.minute,
                           today=today)


@app.route('/properties')
def properties_list():
    q = request.args.get('q', '')
    ptype = (request.args.get('property_type') or '').strip()
    query = Property.query
    if q:
        query = query.filter(
            db.or_(Property.address.ilike(f'%{q}%'), Property.postcode.ilike(f'%{q}%'))
        )
    properties = query.order_by(Property.address).all()
    if ptype:
        # Whole-value, so filtering for Industrial does not sweep up every
        # Light Industrial unit as well.
        properties = [p for p in properties if same_property_type(ptype, p.property_type)]
    return render_template('properties/list.html', properties=properties, q=q,
                           ptype=ptype,
                           type_counts={t: sum(1 for p in Property.query.all()
                                               if same_property_type(t, p.property_type))
                                        for t in PROPERTY_TYPES})


@app.route('/properties/new', methods=['GET', 'POST'])
@requires('create')
def property_new():
    if request.method == 'POST':
        size_raw = request.form.get('size', '').strip()
        prop = Property(
            address=request.form['address'],
            postcode=request.form['postcode'].upper(),
            property_type=request.form.get('property_type'),
            size=float(size_raw) if size_raw else None,
            measurement_type=request.form.get('measurement_type'),
            description=request.form.get('description'),
            residential_use=request.form.get('residential_use') or None,
            council_id=_fcouncil(request.form.get('council_id')),
        )
        if not prop.council_id:
            flash('Choose the local authority. It decides which council’s '
                  'details go on the particulars, so it is not guessed.', 'error')
            return render_template('properties/form.html', prop=None,
                                   errors={'council_id': 'Choose the local authority.'},
                                   **rates_form_context())
        db.session.add(prop)
        db.session.commit()
        audit('create', entity='Property', entity_id=prop.id)
        flash('Property added successfully.', 'success')
        return redirect(url_for('property_detail', id=prop.id))
    return render_template('properties/form.html', prop=None,
                           **rates_form_context())


@app.route('/properties/<int:id>')
def property_detail(id):
    """Everything about a property, on one page.

    There is no separate All details page: the Overview is the record, and it
    is edited in place. /edit still accepts the form post, and answers a GET by
    sending the reader here, so an old link or bookmark still works.
    """
    prop = Property.query.get_or_404(id)
    return render_template('properties/detail.html', prop=prop,
                           folder_labels=FOLDER_LABELS,
                           **rates_form_context())


@app.route('/properties/<int:id>/edit', methods=['GET', 'POST'])
@requires('edit')
def property_edit(id):
    prop = Property.query.get_or_404(id)
    if request.method == 'GET':
        # The Overview is the record. Anything still pointing here goes there.
        return redirect(url_for('property_detail', id=prop.id))
    if request.method == 'POST':
        # Presence-guarded so the property record page, which shows part of the
        # record, cannot blank what it does not display.
        # Website listing details (category/price/photos/brochure) are managed per
        # instruction on the project's Website Listing tab — not on the Property.
        if 'council_id' in request.form and not _fcouncil(request.form.get('council_id')):
            flash('Choose the local authority. It decides which council’s '
                  'details go on the particulars, so it is not guessed.', 'error')
            return render_template('properties/detail.html', prop=prop,
                                   folder_labels=FOLDER_LABELS,
                                   errors={'council_id': 'Choose the local authority.'},
                                   **rates_form_context())
        was_council = prop.council_id
        apply_form_fields(prop, request.form, PROPERTY_FIELDS)
        if 'postcode' in request.form:
            prop.postcode = (request.form.get('postcode') or '').upper()
        db.session.commit()
        if prop.council_id != was_council:
            audit('council-changed', entity='Property', entity_id=prop.id,
                  detail=f'local authority set to {prop.council.name if prop.council else "none"}')
        audit('edit', entity='Property', entity_id=prop.id)
        flash('Property updated.', 'success')
        return _back_to('property_detail', id=prop.id)
    return redirect(url_for('property_detail', id=prop.id))


@app.route('/properties/<int:id>/delete', methods=['POST'])
@requires('delete')
def property_delete(id):
    prop = Property.query.get_or_404(id)
    # Unlink enquiries pointing at this property (keep the enquiry history).
    for enq in prop.enquiries:
        enq.property_id = None
    # Deleting the property cascade-deletes its projects, so unlink any
    # enquiries pointing at those projects too, or the cascade is blocked.
    for project in prop.projects:
        for enq in project.enquiries:
            enq.project_id = None
    # Listings tied to the property by property_id go with it via the
    # relationship's cascade.
    return delete_record(prop, 'Property', 'properties_list')


# ── Business rates reference data ───────────────────────────────────────────
# Councils and multipliers are maintained here rather than in the code, so a
# new borough or next year's figures are a few minutes' typing and not a
# deploy. Nothing on these screens changes a property.

@app.route('/admin/rates')
@requires('admin')
def rates_reference():
    """The councils on record and the multipliers for each tax year."""
    return render_template(
        'admin/rates.html',
        council_list=Council.query.order_by(Council.name).all(),
        multipliers=(RatesMultiplier.query
                     .order_by(RatesMultiplier.tax_year.desc(),
                               RatesMultiplier.name).all()),
        tax_years=br.tax_year_options(date.today()),
        today=date.today())


@app.route('/admin/rates/council', methods=['POST'])
@requires('admin')
def rates_council_save():
    """Add a council, or correct one. Its telephone number reaches every set of
    particulars for every property in that borough, so a change is audited."""
    form = request.form
    raw_id = (form.get('id') or '').strip()
    council = Council.query.get(int(raw_id)) if raw_id.isdigit() else None
    name = (form.get('name') or '').strip()
    if not name:
        flash('A council needs its official name.', 'error')
        return redirect(url_for('rates_reference'))

    clash = Council.query.filter(Council.name == name).first()
    if clash and (not council or clash.id != council.id):
        flash(f'{name} is already on record.', 'error')
        return redirect(url_for('rates_reference'))

    creating = council is None
    if creating:
        council = Council(name=name)
        db.session.add(council)
    was_phone = council.phone
    council.name = name
    council.short_name = (form.get('short_name') or '').strip() or None
    council.phone = (form.get('phone') or '').strip() or None
    council.email = (form.get('email') or '').strip() or None
    council.website = (form.get('website') or '').strip() or None
    council.address = (form.get('address') or '').strip() or None
    council.verified_on = _parse_date(form.get('verified_on'))
    council.active = bool(form.get('active'))
    db.session.commit()

    detail = f'{name}'
    if not creating and was_phone != council.phone:
        detail += f' telephone changed from {was_phone or "none"} to {council.phone or "none"}'
    audit('council-added' if creating else 'council-edited',
          entity='Council', entity_id=council.id, detail=detail)
    flash(f'{name} saved.', 'success')
    return redirect(url_for('rates_reference'))


@app.route('/admin/rates/multiplier', methods=['POST'])
@requires('admin')
def rates_multiplier_save():
    """Add or correct a multiplier for a tax year.

    Verifying one is a deliberate act: ticking the box records who checked it
    against the official source and when, which is the whole point of holding a
    verification date at all.
    """
    form = request.form
    raw_id = (form.get('id') or '').strip()
    row = RatesMultiplier.query.get(int(raw_id)) if raw_id.isdigit() else None

    tax_year = (form.get('tax_year') or '').strip()
    name = (form.get('name') or '').strip()
    value = br.to_multiplier(form.get('value'))
    problems = []
    if not re.fullmatch(r'\d{4}/\d{2}', tax_year):
        problems.append('a tax year written like 2025/26')
    if not name:
        problems.append('a name')
    if value is None or value <= 0:
        problems.append('a multiplier such as 0.555')
    if problems:
        flash('A multiplier needs ' + ', '.join(problems) + '.', 'error')
        return redirect(url_for('rates_reference'))

    creating = row is None
    if creating:
        row = RatesMultiplier(tax_year=tax_year, name=name, value=value)
        db.session.add(row)
    starts, ends = br.tax_year_bounds(tax_year)
    row.tax_year, row.name, row.value = tax_year, name, value
    row.multiplier_type = (form.get('multiplier_type') or '').strip() or None
    row.category = (form.get('category') or '').strip() or None
    row.rv_min = br.to_pence(form.get('rv_min'))
    row.rv_max = br.to_pence(form.get('rv_max'))
    row.starts_on, row.ends_on = starts, ends
    row.source = (form.get('source') or '').strip() or None
    row.active = bool(form.get('active'))
    if form.get('verified'):
        row.verified_on = _parse_date(form.get('verified_on')) or date.today()
    else:
        row.verified_on = None
    db.session.commit()

    audit('multiplier-added' if creating else 'multiplier-edited',
          entity='RatesMultiplier', entity_id=row.id,
          detail=f'{tax_year} {name} at {br.multiplier_str(value)}'
                 + (' (verified)' if row.verified_on else ' (not verified)'))
    flash(f'{name} for {tax_year} saved.', 'success')
    return redirect(url_for('rates_reference'))


# ── Business rates: calculating, saving and confirming ──────────────────────

def _rates_inputs(form, prop=None):
    """Read a rates form into checked values, and say what is wrong with it.

    Everything is parsed here, on the server, from the posted request. The
    browser's own arithmetic is only there to keep the screen responsive; it is
    never trusted, never read back, and never saved.
    """
    errors = {}
    today = date.today()

    tax_year = (form.get('tax_year') or '').strip() or br.tax_year_of(today)
    if not re.fullmatch(r'\d{4}/\d{2}', tax_year):
        errors['tax_year'] = 'Choose a tax year.'
        tax_year = br.tax_year_of(today)

    rv = br.to_pence(form.get('rateable_value'))
    if form.get('rateable_value', '').strip() and rv is None:
        errors['rateable_value'] = 'That is not an amount.'
    elif rv is not None and rv < 0:
        errors['rateable_value'] = 'A rateable value cannot be negative.'
        rv = None
    elif rv is None:
        errors['rateable_value'] = 'Enter the rateable value.'

    # The multiplier. An id must belong to the chosen year — a request that
    # names one from another year is refused rather than quietly used.
    overridden = bool(form.get('multiplier_override'))
    row = None
    value = None
    if overridden:
        value = br.to_multiplier(form.get('multiplier_value'))
        if value is None:
            errors['multiplier_value'] = 'Enter the multiplier to use.'
        elif value > br.MULTIPLIER_SCALE:
            errors['multiplier_value'] = 'A multiplier is a rate in the pound, such as 0.555.'
            value = None
    else:
        raw = (form.get('multiplier_id') or '').strip()
        if raw.isdigit():
            row = RatesMultiplier.query.get(int(raw))
        if row and (row.tax_year != tax_year or not row.active):
            row = None
        if not row:
            if not multiplier_rows(tax_year):
                errors['multiplier_id'] = (
                    f'No multiplier is on record for {tax_year}. Add it under '
                    'More \u2192 Business rates, or choose an earlier year.')
            else:
                errors['multiplier_id'] = 'Choose a multiplier for this tax year.'
        else:
            value = row.value

    relief_type = (form.get('relief_type') or '').strip() or None
    # The one fact the CRM cannot hold, declared rather than assumed. Off
    # unless somebody has ticked it; see br.small_business_rate_relief.
    sbrr_declared = bool(form.get('sbrr_declared'))
    relief_percent = None
    raw_pct = (form.get('relief_percent') or '').strip()
    if raw_pct:
        try:
            from decimal import Decimal as _D
            relief_percent = _D(raw_pct.replace('%', '').strip())
            if relief_percent < 0 or relief_percent > 100:
                errors['relief_percent'] = 'A relief is between 0 and 100 per cent.'
                relief_percent = None
        except Exception:
            errors['relief_percent'] = 'That is not a percentage.'

    def amount(key, allow_negative=False):
        raw = (form.get(key) or '').strip()
        if not raw:
            return None
        parsed = br.to_pence(raw)
        if parsed is None:
            errors[key] = 'That is not an amount.'
            return None
        if parsed < 0 and not allow_negative:
            errors[key] = 'That cannot be negative.'
            return None
        return parsed

    return {
        'tax_year': tax_year,
        'rateable_value': rv,
        'multiplier_row': row,
        'multiplier_value': value,
        'multiplier_overridden': overridden,
        'override_reason': (form.get('override_reason') or '').strip() or None,
        'relief_type': relief_type,
        'sbrr_declared': sbrr_declared,
        'relief_percent': relief_percent,
        'relief_amount': amount('relief_amount'),
        'transitional': amount('transitional', allow_negative=True),
        'supplement': amount('supplement'),
        'supplement_label': (form.get('supplement_label') or '').strip() or None,
        'other_adjustment': amount('other_adjustment', allow_negative=True),
        'notes': (form.get('notes') or '').strip() or None,
    }, errors


def _rates_result(inputs):
    """The calculation, from checked inputs."""
    return br.calculate(
        inputs['rateable_value'], inputs['multiplier_value'],
        relief_percent=inputs['relief_percent'],
        relief_amount_pence=inputs['relief_amount'],
        transitional_pence=inputs['transitional'],
        supplement_pence=inputs['supplement'],
        other_pence=inputs['other_adjustment'],
        sbrr_declared=inputs['sbrr_declared'])


def _rates_payload(prop, inputs, errors, result):
    """What the calculator screen shows: the breakdown, and the assumptions.

    The assumptions are listed before anything is saved, because a figure this
    is going to put on a brochure should not rest on anything the reader has
    not been shown.
    """
    assumptions = []
    if inputs['relief_percent'] or inputs['relief_amount']:
        assumptions.append(
            f"A {inputs['relief_type'] or 'relief'} has been applied because it was "
            'entered on this form. The CRM has not checked eligibility, which '
            'depends on the occupier and on how many properties they hold.')
    if inputs['sbrr_declared']:
        assumptions.append(
            'Small Business Rate Relief has been worked out automatically '
            f'because “{br.SBRR_DECLARATION}” has been ticked on this '
            'form. Nobody has checked that against the ratepayer’s other '
            'holdings, and the relief is lost if they occupy anything else '
            'beyond what the rules allow.')
    if inputs['supplement']:
        assumptions.append(
            f"A supplement of {br.money(inputs['supplement'])} "
            f"({inputs['supplement_label'] or 'unlabelled'}) has been added because "
            'it was entered on this form. No supplement is applied on its own.')
    if inputs['transitional']:
        assumptions.append(
            f"A transitional adjustment of {br.money(inputs['transitional'])} has "
            'been applied because it was entered on this form. Transitional '
            'arrangements are never applied silently.')
    if inputs['multiplier_overridden']:
        assumptions.append(
            'The multiplier was entered by hand rather than taken from the table '
            'for this tax year.')
    row = inputs['multiplier_row']
    if row and not row.verified_on:
        assumptions.append(
            f'The {row.name} for {row.tax_year} has not been verified against '
            'its official source by anyone in the office.')
    assumptions.append(
        'This is an estimate. It assumes nothing about the occupier’s other '
        'properties or circumstances, and is not a figure from the council.')
    if result and result.get('floored'):
        assumptions.append(
            'The deductions came to more than the liability, so the estimate has '
            'been held at zero rather than shown as a negative bill.')

    return {
        'ok': not errors and result is not None,
        'errors': errors,
        'result': None if not result else {
            'rateable_value': br.money(result['rateable_value']),
            'multiplier': br.multiplier_str(result['multiplier']),
            'multiplier_name': (inputs['multiplier_row'].name
                                if inputs['multiplier_row'] else 'Entered by hand'),
            'multiplier_type': (inputs['multiplier_row'].multiplier_type
                                if inputs['multiplier_row'] else 'Other'),
            'overridden': inputs['multiplier_overridden'],
            'base': br.money(result['base']),
            'relief': br.money(result['relief']) if result['relief'] else None,
            'relief_source': result['relief_source'],
            'relief_note': result['relief_note'],
            'relief_percent_used': (br.percent_str(result['relief_percent_used'])
                                    if result['relief_percent_used'] is not None
                                    else None),
            'sbrr_applies': result['sbrr']['applies'],
            'sbrr_percent': (br.percent_str(result['sbrr']['percent'])
                             if result['sbrr']['percent'] is not None else None),
            'adjustments': (br.money(result['adjustments'])
                            if result['adjustments'] else None),
            'total': br.money(result['total']),
            'monthly': br.money(result['monthly']),
            'tax_year': inputs['tax_year'],
            'calculated_on': date.today().strftime('%d %b %Y'),
            'lines': [(label, br.money(value)) for label, value in result['lines']],
        },
        'assumptions': assumptions,
        # Said whether or not a figure could be produced, so the relief panel
        # never sits silent. A year with no multiplier still explains the
        # relief position.
        'relief_note': (result['relief_note'] if result else
                        br.small_business_rate_relief(
                            inputs['rateable_value'],
                            inputs['sbrr_declared'])['reason']),
        'relief_source': result['relief_source'] if result else None,
        'tax_year': inputs['tax_year'],
        'has_multipliers': bool(multiplier_rows(inputs['tax_year'])),
    }


@app.route('/properties/<int:id>/rates/calculate', methods=['POST'])
@requires('edit')
def property_rates_calculate(id):
    """Work the figure out, and save nothing.

    The screen calls this on every change so the breakdown always matches the
    inputs. Saving is a separate, deliberate act.
    """
    prop = Property.query.get_or_404(id)
    inputs, errors = _rates_inputs(request.form, prop)
    result = None if errors else _rates_result(inputs)
    return jsonify(_rates_payload(prop, inputs, errors, result))


@app.route('/properties/<int:id>/rates/save', methods=['POST'])
@requires('edit')
def property_rates_save(id):
    """Keep the estimate, having worked it out again here.

    The posted total is ignored entirely. Whatever the browser calculated, the
    figure that is stored is the one this server produced from the inputs.
    """
    prop = Property.query.get_or_404(id)
    inputs, errors = _rates_inputs(request.form, prop)
    result = None if errors else _rates_result(inputs)
    if errors or not result:
        flash('The rates calculation could not be saved: '
              + '; '.join(errors.values()), 'error')
        return _back_to('property_detail', id=prop.id)

    # The previous estimate becomes history rather than being overwritten.
    for old in prop.rates_calculations:
        old.is_current = False

    row = inputs['multiplier_row']
    calc = RatesCalculation(
        property_id=prop.id, is_current=True,
        tax_year=inputs['tax_year'],
        rateable_value=inputs['rateable_value'],
        multiplier_id=row.id if row else None,
        multiplier_value=inputs['multiplier_value'],
        multiplier_name=row.name if row else 'Entered by hand',
        multiplier_type=row.multiplier_type if row else 'Other',
        multiplier_overridden=inputs['multiplier_overridden'],
        override_reason=inputs['override_reason'],
        base_payable=result['base'],
        relief_type=(inputs['relief_type']
                     or (br.SBRR_NAME if result['relief_source'] == 'automatic'
                         else None)),
        relief_percent=(inputs['relief_percent']
                        if result['relief_source'] == 'manual'
                        else result['relief_percent_used']),
        relief_amount=inputs['relief_amount'],
        relief_source=result['relief_source'],
        sbrr_declared=inputs['sbrr_declared'],
        transitional=inputs['transitional'],
        supplement=inputs['supplement'],
        supplement_label=inputs['supplement_label'],
        other_adjustment=inputs['other_adjustment'],
        estimated_payable=result['total'],
        notes=inputs['notes'],
        calculated_on=date.today(),
        calculated_by=getattr(current_user, 'username', None))
    db.session.add(calc)
    db.session.commit()

    detail = (f"{inputs['tax_year']} estimate {br.money(result['total'])} "
              f"at {br.multiplier_str(inputs['multiplier_value'])}")
    if inputs['multiplier_overridden']:
        detail += ' (multiplier overridden by hand)'
    audit('rates-calculated', entity='Property', entity_id=prop.id, detail=detail)
    flash(f"Estimated business rates saved: {br.money(result['total'])} "
          f"for {inputs['tax_year']}.", 'success')
    return _back_to('property_detail', id=prop.id)


@app.route('/properties/<int:id>/rates/suggest')
@requires('view')
def property_rates_suggest(id):
    """What the CRM would propose for a tax year and rateable value."""
    prop = Property.query.get_or_404(id)
    tax_year = (request.args.get('tax_year') or br.tax_year_of(date.today())).strip()
    rv = br.to_pence(request.args.get('rateable_value'))
    pick = suggest_multiplier_for(tax_year, rv, prop.property_type)
    rows = multiplier_rows(tax_year)
    return jsonify({
        'suggested_id': pick['id'] if pick else None,
        'empty': not rows,
        'message': (f'No multiplier is on record for {tax_year}. Add it under '
                    'More \u2192 Business rates, or choose an earlier year.'
                    if not rows else None),
        'why': pick['why'] if pick else None,
        'verified': bool(pick and pick.get('verified_on')) if pick else False,
        'options': [{'id': r['id'], 'name': r['name'],
                     'type': r['multiplier_type'],
                     'value': br.multiplier_str(r['value']),
                     'verified': bool(r['verified_on'])} for r in rows],
    })


@app.route('/properties/<int:id>/brochure/upload', methods=['POST'])
def brochure_upload(id):
    prop = Property.query.get_or_404(id)
    f = request.files.get('brochure')
    if f and f.filename:
        prop.brochure_data     = f.read()
        prop.brochure_filename = f.filename
        prop.brochure_size     = len(prop.brochure_data)
        db.session.commit()
        flash('Brochure uploaded.', 'success')
    return redirect(url_for('property_edit', id=id))


@app.route('/properties/<int:id>/brochure/download')
def brochure_download(id):
    from flask import send_file
    import io
    prop = Property.query.get_or_404(id)
    if not prop.brochure_data:
        flash('No brochure attached.', 'warning')
        return redirect(url_for('property_detail', id=id))
    return send_file(io.BytesIO(prop.brochure_data),
                     mimetype='application/pdf',
                     as_attachment=True,
                     download_name=prop.brochure_filename or 'brochure.pdf')


@app.route('/properties/<int:id>/brochure/delete', methods=['POST'])
def brochure_delete(id):
    prop = Property.query.get_or_404(id)
    prop.brochure_data = prop.brochure_filename = prop.brochure_size = None
    db.session.commit()
    flash('Brochure removed.', 'info')
    return redirect(url_for('property_edit', id=id))


@app.route('/properties/<int:id>/floorplan/upload', methods=['POST'])
def floorplan_upload(id):
    prop = Property.query.get_or_404(id)
    f = request.files.get('floor_plan')
    if f and f.filename:
        prop.floor_plan_data     = f.read()
        prop.floor_plan_filename = f.filename
        prop.floor_plan_size     = len(prop.floor_plan_data)
        db.session.commit()
        flash('Floor plan uploaded.', 'success')
    return redirect(url_for('property_edit', id=id))


@app.route('/properties/<int:id>/floorplan/download')
def floorplan_download(id):
    from flask import send_file
    import io
    prop = Property.query.get_or_404(id)
    if not prop.floor_plan_data:
        flash('No floor plan attached.', 'warning')
        return redirect(url_for('property_detail', id=id))
    return send_file(io.BytesIO(prop.floor_plan_data),
                     mimetype='application/pdf',
                     as_attachment=True,
                     download_name=prop.floor_plan_filename or 'floorplan.pdf')


@app.route('/properties/<int:id>/floorplan/delete', methods=['POST'])
def floorplan_delete(id):
    prop = Property.query.get_or_404(id)
    prop.floor_plan_data = prop.floor_plan_filename = prop.floor_plan_size = None
    db.session.commit()
    flash('Floor plan removed.', 'info')
    return redirect(url_for('property_edit', id=id))


# ── Transactions ────────────────────────────────────────────────────────────

# ── Transactions: the firm's figures ─────────────────────────────────────────
# Everything on the Transactions page is worked out here, from the records
# themselves, every time the page is asked for. Nothing is cached and no total
# is written back to the database, so adding, editing, completing or deleting
# a transaction changes the dashboard on the next load with nothing to refresh.


def _month_start(d):
    return date(d.year, d.month, 1)


def _month_shift(d, months):
    """The first of the month `months` away from d, forwards or backwards."""
    total = (d.year * 12 + d.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)


def _in_month(when, first_of_month):
    """Whether a date falls in that calendar month. Missing dates never do."""
    return bool(when) and first_of_month <= when < _month_shift(first_of_month, 1)


def _change(now, before):
    """How this month compares with last, honestly.

    A percentage against nothing is meaningless, so a month following a zero
    says so rather than showing an invented rise.
    """
    now, before = float(now or 0), float(before or 0)
    if before == 0:
        if now == 0:
            return {'kind': 'none', 'pct': None,
                    'label': 'No previous-month comparison'}
        return {'kind': 'new', 'pct': None, 'label': 'New'}
    pct = (now - before) / abs(before) * 100.0
    if abs(pct) < 0.05:
        return {'kind': 'flat', 'pct': 0.0, 'label': 'No change'}
    kind = 'up' if pct > 0 else 'down'
    return {'kind': kind, 'pct': round(pct, 1),
            'label': f'{abs(pct):,.1f}% on last month'}


def counting_transactions():
    """Every transaction that belongs in the figures.

    Fallen-through and archived transactions are dropped here, once, so no
    total further down can accidentally include them.
    """
    return [t for t in Transaction.query.options(
        db.joinedload(Transaction.payments)).all() if t.counts_towards_totals]


def transaction_dashboard(rows=None):
    """The KPI cards. Real records only — every figure traces to a row."""
    rows = counting_transactions() if rows is None else rows
    this_month = _month_start(date.today())
    last_month = _month_shift(this_month, -1)

    completed = [t for t in rows if t.has_completed]
    billed_rows = [t for t in rows if t.is_billed]

    def completed_in(m):
        return [t for t in completed if _in_month(t.completion_date, m)]

    def billed_in(m):
        return sum(t.net_commission for t in billed_rows
                   if _in_month(t.invoice_date, m))

    # Two different sums, in two different units, and they must not be mixed.
    #
    # What the firm EARNS is its fee, net of VAT — that is the income figure,
    # and the card says so.
    #
    # What a client OWES is the invoice, VAT included, because that is the
    # figure on the invoice and the figure they pay. Outstanding is therefore
    # invoice minus received, per transaction, exactly as the record page and
    # the table footer already work it out.
    #
    # It used to be billed(net) − received(gross), which understated what was
    # owed by the whole of the VAT on everything billed.
    billed_total = sum(t.net_commission for t in billed_rows)        # net
    invoiced_total = sum(t.total_invoice for t in billed_rows)       # gross
    received_total = sum(t.commission_received for t in rows)        # gross
    completed_now = completed_in(this_month)
    completed_before = completed_in(last_month)
    billed_now = billed_in(this_month)

    return {
        'total_count':      len(rows),
        'excluded_count':   Transaction.query.count() - len(rows),
        'completed_count':  len(completed),
        'completed_month':  len(completed_now),
        'completed_change': _change(len(completed_now), len(completed_before)),
        'billed_total':     round(billed_total, 2),
        'billed_month':     round(billed_now, 2),
        'billed_change':    _change(billed_now, billed_in(last_month)),
        'received_total':   round(received_total, 2),
        'invoiced_total':   round(invoiced_total, 2),
        # Summed per transaction rather than as two grand totals, so this card
        # can never disagree with the Outstanding column beneath it.
        'outstanding_total': round(sum(t.outstanding for t in billed_rows), 2),
        'overdue_total':    round(sum(t.outstanding for t in billed_rows
                                      if t.is_overdue), 2),
        'value_total':      round(sum(t.commission_basis for t in rows), 2),
        'value_completed':  round(sum(t.commission_basis for t in completed), 2),
        'avg_commission':   round(sum(t.net_commission for t in completed)
                                  / len(completed), 2) if completed else None,
        'this_month_label': this_month.strftime('%B %Y'),
        'last_month_label': last_month.strftime('%B %Y'),
    }


# How much of a deal's fee to count while it is still in progress. A deal with
# solicitors instructed is far likelier to complete than one just agreed, and
# counting either at its full value would overstate what is coming in. Change
# these figures to match how the office actually converts.
PIPELINE_WEIGHTS = {
    'Draft': 0.0,
    'In Progress': 0.10,
    'Terms Agreed': 0.50,
    'Solicitors Instructed': 0.80,
}


def _annual_value(price, unit):
    """A listing's asking figure as a yearly sum, so fees compare like for like.

    A sale price is the sum itself; a rent per calendar month becomes a year's
    rent; anything else is already yearly. Price on application is worth
    nothing here, because there is no price to charge a fee on.
    """
    if not price:
        return 0.0
    unit = (unit or '').lower()
    if unit == 'poa':
        return 0.0
    if unit == 'pcm':
        return float(price) * 12
    return float(price)


def stock_fee_value():
    """What the fee on everything currently available would come to.

    Only stock carrying a fee is valued. An instruction with no fee recorded
    is counted separately and left out of the total, rather than being valued
    at nothing or at a rate nobody agreed to.
    """
    # A listing with no instruction behind it is still a unit on the market, so
    # it is counted as stock and reported as unpriced rather than dropped.
    available = [
        lst for lst in Listing.query.all()
        if lst.is_available
        and (lst.project is None
             or lst.project.instruction_type in (INSTRUCTION_FOR_SALE, INSTRUCTION_TO_LET))
    ]
    fee_total = asking_total = 0.0
    valued = no_fee = 0
    sale_fee = let_fee = 0.0
    for lst in available:
        project = lst.project
        value = _annual_value(lst.listing_price, lst.listing_price_unit)
        asking_total += value
        if project is None:
            no_fee += 1
            continue
        if project.fee_fixed:
            fee = float(project.fee_fixed)
        elif project.fee_percent and value:
            fee = value * float(project.fee_percent) / 100.0
        else:
            no_fee += 1
            continue
        fee_total += fee
        valued += 1
        if project.instruction_type == INSTRUCTION_FOR_SALE:
            sale_fee += fee
        else:
            let_fee += fee
    return {
        'fee_total': round(fee_total, 2),
        'sale_fee': round(sale_fee, 2),
        'let_fee': round(let_fee, 2),
        'asking_total': round(asking_total, 2),
        'stock_count': len(available),
        'valued': valued,
        'no_fee': no_fee,
    }


def transaction_extras(rows, everyone):
    """The figures behind the headline ones: pipeline, speed and conversion.

    `rows` is what counts towards the totals; `everyone` includes the deals
    that fell through, which conversion needs in order to mean anything.
    """
    # ── Value done, split by what kind of deal it was ──
    sales = [t for t in rows if t.is_sale]
    lettings = [t for t in rows if t.is_letting]

    def summarise(group):
        done = [t for t in group if t.has_completed]
        return {
            'count': len(group),
            'value': round(sum(t.commission_basis for t in group), 2),
            'completed': len(done),
            'completed_value': round(sum(t.commission_basis for t in done), 2),
            'commission': round(sum(t.net_commission for t in done), 2),
        }

    # ── Deals still in play, discounted by how far along they are ──
    pipeline = weighted = 0.0
    in_play = 0
    for t in rows:
        weight = PIPELINE_WEIGHTS.get(t.status)
        if weight is None or t.has_completed:
            continue
        in_play += 1
        pipeline += t.net_commission
        weighted += t.net_commission * weight

    # ── How long things take ──
    def started(t):
        """When the clock started: the instruction, or the deal itself."""
        if t.project and t.project.instruction_date:
            return t.project.instruction_date
        return t.transaction_date

    spans = [(t.completion_date - started(t)).days for t in rows
             if t.has_completed and started(t) and t.completion_date
             and t.completion_date >= started(t)]
    waits = [(p.received_on - t.invoice_date).days
             for t in rows for p in t.payments
             if t.invoice_date and p.received_on and p.received_on >= t.invoice_date]

    # ── Won against lost ──
    lost = [t for t in everyone if t.status == 'Fallen Through']
    settled = len([t for t in rows if t.has_completed]) + len(lost)

    # ── Who did it ──
    board = {}
    for t in rows:
        who = fee_earner_name(t.fee_earner_id, t.fee_earner)
        if not who:
            continue
        row = board.setdefault(who, {
            'name': who, 'completed': 0, 'billed': 0.0,
            'received': 0.0, 'live': 0})
        if t.has_completed:
            row['completed'] += 1
        else:
            row['live'] += 1
        if t.is_billed:
            row['billed'] += t.net_commission
            row['received'] += t.commission_received
    for row in board.values():
        row['billed'] = round(row['billed'], 2)
        row['received'] = round(row['received'], 2)

    return {
        'sales': summarise(sales),
        'lettings': summarise(lettings),
        'pipeline': round(pipeline, 2),
        'weighted': round(weighted, 2),
        'in_play': in_play,
        'weights': sorted(PIPELINE_WEIGHTS.items(), key=lambda kv: kv[1]),
        'days_to_complete': round(sum(spans) / len(spans)) if spans else None,
        'completions_measured': len(spans),
        'days_to_paid': round(sum(waits) / len(waits)) if waits else None,
        'payments_measured': len(waits),
        'lost_count': len(lost),
        'conversion': round(len([t for t in rows if t.has_completed])
                            / settled * 100, 1) if settled else None,
        'board': sorted(board.values(), key=lambda r: -r['billed']),
    }


TRANSACTION_PERIODS = [('month', 'Month'), ('quarter', 'Quarter'), ('year', 'Year')]


def _bucket_of(when, period):
    """Which chart column a date belongs in: (sort key, label)."""
    if not when:
        return None
    if period == 'year':
        return (when.year, 0), str(when.year)
    if period == 'quarter':
        q = (when.month - 1) // 3 + 1
        return (when.year, q), f'Q{q} {when.year}'
    return (when.year, when.month), when.strftime('%b %y')


def _bucket_keys(period, ahead=0):
    """The columns to draw, oldest first.

    Money already earned is behind us, so those views look back. Commission
    still expected is ahead of us, so that view gives most of its columns to
    the months to come. `ahead` is how many of them fall after the one we are
    in; the number of columns stays the same either way.
    """
    today = date.today()
    if period == 'year':
        span, step = 5, lambda i: date(today.year + i, 1, 1)
    elif period == 'quarter':
        span, step = 8, lambda i: _month_shift(_month_start(today), 3 * i)
    else:
        span, step = 12, lambda i: _month_shift(_month_start(today), i)
    ahead = max(0, min(ahead, span - 1))
    offsets = range(ahead - span + 1, ahead + 1)
    seen, out = set(), []
    for i in offsets:
        key = _bucket_of(step(i), period)
        if key and key[0] not in seen:
            seen.add(key[0])
            out.append(key)
    return out

# ── The three ways of looking at the chart ───────────────────────────────────

TRANSACTION_VIEWS = [
    ('expected', 'Expected Commission'),
    ('count',    'Number of Transactions'),
    ('target',   'Performance Against Target'),
]

# Where commission is expected to come from. A transaction sits in exactly one
# of these, checked in this order, so nothing is counted twice.
EXPECTED_STAGES = [
    ('terms',      'Terms Agreed',                 '#9fb0cb'),
    ('solicitors', 'Solicitors Instructed',        '#5b7bb0'),
    ('awaiting',   'Completed, awaiting invoice',  '#26406e'),
    ('invoiced',   'Invoiced, awaiting payment',   '#b5762c'),
]

# Where a transaction has got to. Part paid sits with commission billed: the
# invoice is out, so that is the stage it has reached.
COUNT_STAGES = [
    ('terms',      'Terms Agreed',          '#9fb0cb'),
    ('solicitors', 'Solicitors Instructed', '#5b7bb0'),
    ('completed',  'Completed',             '#26406e'),
    ('billed',     'Commission Billed',     '#b5762c'),
    ('paid',       'Paid',                  '#2f7a4f'),
    ('fallen',     'Fallen Through',        '#b3463c'),
]

COUNT_STATUS_STAGE = {
    'Terms Agreed': 'terms', 'Solicitors Instructed': 'solicitors',
    'Completed': 'completed', 'Commission Billed': 'billed',
    'Part Paid': 'billed', 'Paid': 'paid', 'Fallen Through': 'fallen',
}

# How close to target still counts as close.
TARGET_NEAR = float(os.environ.get('TARGET_NEAR', '85'))


def expected_stage(t):
    """The one stage a transaction's commission is still expected in.

    Nothing that fell through, was archived or has been paid in full is
    expected to earn again, so those return nothing at all.
    """
    if not t.counts_towards_totals or t.status == 'Paid':
        return None
    if t.is_billed and t.outstanding > 0.005:
        return 'invoiced'
    if t.has_completed and not t.is_billed:
        return 'awaiting'
    if t.status == 'Solicitors Instructed':
        return 'solicitors'
    if t.status == 'Terms Agreed':
        return 'terms'
    return None


def expected_date(t, stage):
    """When the money for that stage is expected to be due."""
    if stage == 'invoiced':
        return t.payment_due_date or t.invoice_date
    if stage == 'awaiting':
        return t.completion_date
    return t.expected_completion_date or t.completion_date


def expected_amount(t, stage):
    """What is still expected from it, net of VAT.

    An invoice part paid is only expected to bring in what is left, and never
    more than the commission itself, so VAT already collected is not counted
    as commission still to come.
    """
    if stage == 'invoiced':
        return round(min(t.outstanding, t.net_commission), 2)
    return t.net_commission


def count_stage(t):
    return COUNT_STATUS_STAGE.get(t.status)


def count_date(t, stage):
    """The date that put a transaction into the stage it is in."""
    if stage == 'paid':
        paid = [p.received_on for p in t.payments if p.received_on]
        return max(paid) if paid else (t.invoice_date or t.completion_date)
    if stage == 'billed':
        return t.invoice_date or t.completion_date
    if stage == 'completed':
        return t.completion_date
    return (t.expected_completion_date or t.completion_date
            or t.transaction_date
            or (t.created_at.date() if t.created_at else None))


def bucket_key_text(key, period):
    """A period as text, for a link back to the transactions behind a column."""
    year, second = key
    if period == 'year':
        return str(year)
    if period == 'quarter':
        return f'{year}-Q{second}'
    return f'{year}-{second:02d}'


def _stack(columns, stages, peak):
    """Turn each column's per-stage figures into stacked segment heights."""
    for col in columns:
        running = 0.0
        col['segments'] = []
        for key, label, colour in stages:
            value = col['stages'][key]['value']
            if not value:
                continue
            height = value / peak * 100 if peak else 0
            col['segments'].append({
                'key': key, 'label': label, 'colour': colour,
                'value': value, 'count': col['stages'][key]['count'],
                'height': round(height, 2), 'bottom': round(running, 2),
            })
            running += height
    return columns


# How much of the expected-commission chart is given to the months to come.
EXPECTED_AHEAD = {'month': 8, 'quarter': 5, 'year': 3}


def expected_commission_chart(rows, period='month'):
    """Commission still expected, by the stage it is expected from."""
    keys = _bucket_keys(period, ahead=EXPECTED_AHEAD.get(period, 8))
    order = {k: i for i, (k, _) in enumerate(keys)}
    columns = [{'key': k, 'label': lbl, 'period_key': bucket_key_text(k, period),
                'total': 0.0, 'count': 0,
                'stages': {s: {'value': 0.0, 'count': 0} for s, _, _ in EXPECTED_STAGES}}
               for k, lbl in keys]
    undated = in_view = 0
    for t in rows:
        stage = expected_stage(t)
        if not stage:
            continue
        when = expected_date(t, stage)
        if not when:
            undated += 1
            continue
        b = _bucket_of(when, period)
        if not b or b[0] not in order:
            continue
        col = columns[order[b[0]]]
        col['stages'][stage]['value'] += expected_amount(t, stage)
        col['stages'][stage]['count'] += 1
        col['total'] += expected_amount(t, stage)
        col['count'] += 1
        in_view += 1
    for col in columns:
        col['total'] = round(col['total'], 2)
        for st in col['stages'].values():
            st['value'] = round(st['value'], 2)
    peak = max([c['total'] for c in columns] + [0.0])
    return {
        'view': 'expected', 'period': period, 'money': True,
        'columns': _stack(columns, EXPECTED_STAGES, peak),
        'stages': EXPECTED_STAGES, 'peak': peak,
        'total': round(sum(c['total'] for c in columns), 2),
        'count': in_view, 'undated': undated,
        'axis': [money_short(peak * f) for f in (1, 0.75, 0.5, 0.25)],
        'zero': '£0',
    }


# Two of the counting stages are placed by a date that has not happened yet,
# so this view reaches a little way forward as well.
COUNT_AHEAD = {'month': 3, 'quarter': 2, 'year': 1}


def transaction_count_chart(rows, period='month'):
    """How many transactions sit at each stage, period by period."""
    keys = _bucket_keys(period, ahead=COUNT_AHEAD.get(period, 3))
    order = {k: i for i, (k, _) in enumerate(keys)}
    columns = [{'key': k, 'label': lbl, 'period_key': bucket_key_text(k, period),
                'total': 0, 'count': 0,
                'stages': {s: {'value': 0, 'count': 0} for s, _, _ in COUNT_STAGES}}
               for k, lbl in keys]
    undated = elsewhere = 0
    for t in rows:
        stage = count_stage(t)
        if not stage:
            elsewhere += 1
            continue
        when = count_date(t, stage)
        if not when:
            undated += 1
            continue
        b = _bucket_of(when, period)
        if not b or b[0] not in order:
            continue
        col = columns[order[b[0]]]
        col['stages'][stage]['value'] += 1
        col['stages'][stage]['count'] += 1
        col['total'] += 1
        col['count'] += 1
    peak = max([c['total'] for c in columns] + [0])
    return {
        'view': 'count', 'period': period, 'money': False,
        'columns': _stack(columns, COUNT_STAGES, peak),
        'stages': COUNT_STAGES, 'peak': peak,
        'total': sum(c['total'] for c in columns),
        'count': sum(c['total'] for c in columns),
        'undated': undated, 'elsewhere': elsewhere,
        'axis': [f'{round(peak * f):,}' for f in (1, 0.75, 0.5, 0.25)],
        'zero': '0',
    }


def target_for(period, key):
    """The target for one column, or None if nobody has set one.

    A quarter or a year with no figure of its own is added up from the months
    inside it, so entering monthly targets is enough on its own. Nothing is
    ever invented: with no months entered either, there is no target.
    """
    year, second = key
    own = CommissionTarget.query.filter_by(
        period_type=period, period_key=bucket_key_text(key, period)).first()
    if own:
        return float(own.amount), True
    if period == 'month':
        return None, False
    months = range((second - 1) * 3 + 1, (second - 1) * 3 + 4) if period == 'quarter' \
        else range(1, 13)
    parts = [t.amount for t in CommissionTarget.query.filter(
        CommissionTarget.period_type == 'month',
        CommissionTarget.period_key.in_([f'{year}-{m:02d}' for m in months])).all()]
    if parts:
        return round(float(sum(parts)), 2), False
    if period == 'year':
        quarters = [t.amount for t in CommissionTarget.query.filter(
            CommissionTarget.period_type == 'quarter',
            CommissionTarget.period_key.in_([f'{year}-Q{q}' for q in range(1, 5)])).all()]
        if quarters:
            return round(float(sum(quarters)), 2), False
    return None, False


def target_performance_chart(rows, period='month'):
    """What was secured and billed against what the office aimed at."""
    keys = _bucket_keys(period)
    order = {k: i for i, (k, _) in enumerate(keys)}
    columns = [{'key': k, 'label': lbl, 'period_key': bucket_key_text(k, period),
                'secured': 0.0, 'billed': 0.0, 'secured_count': 0, 'billed_count': 0}
               for k, lbl in keys]
    for t in rows:
        if t.has_completed:
            b = _bucket_of(t.completion_date, period)
            if b and b[0] in order:
                columns[order[b[0]]]['secured'] += t.net_commission
                columns[order[b[0]]]['secured_count'] += 1
        if t.is_billed:
            b = _bucket_of(t.invoice_date, period)
            if b and b[0] in order:
                columns[order[b[0]]]['billed'] += t.net_commission
                columns[order[b[0]]]['billed_count'] += 1

    any_target = False
    for col in columns:
        col['secured'] = round(col['secured'], 2)
        col['billed'] = round(col['billed'], 2)
        target, exact = target_for(period, col['key'])
        col['target'] = target
        col['target_is_own'] = exact
        any_target = any_target or target is not None
        if target:
            col['achieved'] = round(col['secured'] / target * 100, 1)
            col['variance'] = round(col['secured'] - target, 2)
            col['state'] = ('over' if col['achieved'] >= 100
                            else 'near' if col['achieved'] >= TARGET_NEAR else 'under')
        else:
            col['achieved'] = col['variance'] = None
            col['state'] = 'none'

    peak = max([max(c['secured'], c['billed'], c['target'] or 0.0) for c in columns] + [0.0])
    for col in columns:
        col['secured_h'] = round(col['secured'] / peak * 100, 2) if peak else 0
        col['billed_h'] = round(col['billed'] / peak * 100, 2) if peak else 0
        col['target_h'] = round(col['target'] / peak * 100, 2) if peak and col['target'] else None

    totals_target = sum(c['target'] for c in columns if c['target'])
    secured = round(sum(c['secured'] for c in columns), 2)
    return {
        'view': 'target', 'period': period, 'money': True, 'columns': columns,
        'peak': peak, 'any_target': any_target,
        'total': secured,
        'total_billed': round(sum(c['billed'] for c in columns), 2),
        'total_target': round(totals_target, 2) if totals_target else None,
        'total_achieved': round(secured / totals_target * 100, 1) if totals_target else None,
        'total_variance': round(secured - totals_target, 2) if totals_target else None,
        'near': TARGET_NEAR,
        'axis': [money_short(peak * f) for f in (1, 0.75, 0.5, 0.25)],
        'zero': '£0',
    }


def transaction_chart(rows=None, period='month', view='expected', everyone=None):
    """The dashboard chart, in whichever of the three views was asked for.

    The counting view has a Fallen through stage, so it is given every
    transaction. The two money views are given only the ones that count,
    because nothing that fell through will ever be billed.
    """
    period = period if period in dict(TRANSACTION_PERIODS) else 'month'
    view = view if view in dict(TRANSACTION_VIEWS) else 'expected'
    rows = counting_transactions() if rows is None else rows
    if view == 'count':
        return transaction_count_chart(everyone if everyone is not None else rows, period)
    if view == 'target':
        return target_performance_chart(rows, period)
    return expected_commission_chart(rows, period)


def allocate_project_ref(instruction_type):
    """Take the next reference for this kind of instruction, e.g. L004 or S012.

    Each series counts on its own, so a letting and a sale never collide. The
    counter is read with its row locked on Postgres, so two requests creating a
    project at the same moment queue rather than both reading the same number.

    The counter is a high-water mark, not a count of projects: it only moves
    forward, so a deleted project's number is retired rather than reused, and
    no other project is renumbered to close the gap.

    Call inside the request that creates the project; the caller's commit makes
    both the number and the project permanent.
    """
    series = project_ref_series(instruction_type)
    letter = PROJECT_REF_SERIES[series]
    locking = db.engine.dialect.name == 'postgresql'

    def _claim():
        q = db.session.query(RefCounter).filter_by(name=f'project_{series}')
        if locking:
            q = q.with_for_update()
        return q.one_or_none()

    row = _claim()
    if row is None:
        # First call for this series on this database. Start above anything
        # already carrying that letter, so a number is never issued twice.
        highest = 0
        for (ref,) in db.session.query(Project.project_ref).filter(
                Project.project_ref.isnot(None)).all():
            text_ref = str(ref).strip().upper()
            # Tolerate a reference written without the CR- prefix: earlier
            # numbering passes used the bare letter.
            if text_ref.startswith(PROJECT_REF_PREFIX.upper()):
                text_ref = text_ref[len(PROJECT_REF_PREFIX):]
            if not text_ref.startswith(letter):
                continue
            tail = text_ref[len(letter):]
            # Guard against L matching MA001 and the like.
            if tail[:1].isalpha():
                continue
            digits = ''.join(ch for ch in tail if ch.isdigit())
            if digits:
                highest = max(highest, int(digits))
        db.session.add(RefCounter(name=f'project_{series}', value=highest))
        db.session.flush()
        row = _claim()

    row.value = (row.value or 0) + 1
    db.session.flush()
    return format_project_ref(series, row.value)


TRANSACTION_REF_SERIES = 'transaction'


def next_transaction_reference():
    """The next TR-0001, taken from a counter that only moves forward.

    It used to be the highest reference in the table plus one, which handed
    the same number out twice: delete TR-0005 and the next transaction created
    was TR-0005 again, and two created at the same moment both read the same
    highest. The counter is a high-water mark instead, read with its row
    locked on Postgres, so a number is issued once and a deleted transaction's
    number is retired rather than reissued.
    """
    locking = db.engine.dialect.name == 'postgresql'

    def _claim():
        q = db.session.query(RefCounter).filter_by(name=TRANSACTION_REF_SERIES)
        if locking:
            q = q.with_for_update()
        return q.one_or_none()

    row = _claim()
    if row is None:
        # First call on this database: start above everything already issued.
        highest = 0
        for (ref,) in db.session.query(Transaction.reference).filter(
                Transaction.reference.isnot(None)).all():
            digits = ''.join(ch for ch in str(ref) if ch.isdigit())
            if digits:
                highest = max(highest, int(digits))
        db.session.add(RefCounter(name=TRANSACTION_REF_SERIES, value=highest))
        db.session.flush()
        row = _claim()

    # Step over anything already taken. The counter is seeded once from the
    # table, so a reference that arrived afterwards without coming through
    # here — a data import, a reference put right by hand in the database —
    # is invisible to it, and handing that number out again is a unique
    # constraint violation and a 500 on save. Skipping is cheap and the
    # counter still only ever moves forward, so no number is reused.
    #
    # Bounded, because a bug that made every candidate look taken would
    # otherwise spin here for ever. A hundred in a row means something is
    # wrong that skipping cannot fix, and the constraint can say so.
    for _ in range(100):
        row.value = (row.value or 0) + 1
        candidate = f'TR-{row.value:04d}'
        taken = db.session.query(Transaction.id).filter(
            Transaction.reference == candidate).first()
        if not taken:
            db.session.flush()
            return candidate
    db.session.flush()
    return f'TR-{row.value:04d}'




TRANSACTION_STATUS_CLASS = {
    'Draft': 'st-draft', 'In Progress': 'st-progress', 'Terms Agreed': 'st-terms',
    'Solicitors Instructed': 'st-solicitors', 'Completed': 'st-completed',
    'Commission Billed': 'st-billed', 'Part Paid': 'st-part', 'Paid': 'st-paid',
    'Fallen Through': 'st-fallen', 'Archived': 'st-archived',
}
app.jinja_env.globals['status_class'] = \
    lambda st: TRANSACTION_STATUS_CLASS.get(st, 'st-draft')
app.jinja_env.globals['PROPERTY_TYPES'] = PROPERTY_TYPES
app.jinja_env.globals['property_type_options'] = property_type_options
def can_edit():
    """Whether the person looking may change records.

    A global rather than a template variable, because an imported macro does
    not inherit the page's context and would otherwise have no way to ask.
    """
    try:
        return bool(current_user.is_authenticated and current_user.can('edit'))
    except Exception:
        return False


app.jinja_env.globals['can_edit'] = can_edit
app.jinja_env.globals['property_photographs'] = property_photographs
app.jinja_env.globals['gallery_photos'] = gallery_photos
def zoopla_summary_limit():
    """The character limit Zoopla applies to the summary field."""
    try:
        import zoopla_feed as zf
        return zf.SUMMARY_LIMIT
    except Exception:
        return 2000


app.jinja_env.globals['zoopla_summary_limit'] = zoopla_summary_limit
app.jinja_env.globals['contact_label'] = contact_label
app.jinja_env.globals['fee_earners'] = fee_earners
app.jinja_env.globals['fee_earner_name'] = fee_earner_name
app.jinja_env.globals['ORG_TYPES'] = ORG_TYPES
app.jinja_env.globals['ORG_STATUSES'] = ORG_STATUSES
app.jinja_env.globals['ORG_STATUS_NAMES'] = ORG_STATUS_NAMES
app.jinja_env.globals['ORG_ROLES'] = ORG_ROLES
app.jinja_env.globals['ORG_ROLE_NAMES'] = ORG_ROLE_NAMES
app.jinja_env.globals['TRANSACTION_KINDS'] = TRANSACTION_KINDS
app.jinja_env.globals['transaction_kind'] = transaction_kind
app.jinja_env.globals['money_gbp'] = money_gbp
app.jinja_env.globals['money_short'] = money_short
app.jinja_env.globals['TRANSACTION_STATUSES'] = TRANSACTION_STATUSES
STAGE_CLASS = {
    'Draft': 'st-draft', 'In Progress': 'st-progress', 'Under Offer': 'st-offer',
    'Terms Agreed': 'st-terms', 'Solicitors Instructed': 'st-solicitors',
    'Completed': 'st-completed', 'Fallen Through': 'st-fallen',
    'Archived': 'st-archived',
}
PAYMENT_CLASS = {
    'Not Billed': 'st-notbilled', 'Commission Billed': 'st-billed',
    'Part Paid': 'st-part', 'Paid': 'st-paid',
}
app.jinja_env.globals['stage_class'] = lambda v: STAGE_CLASS.get(v, 'st-draft')
app.jinja_env.globals['payment_class'] = lambda v: PAYMENT_CLASS.get(v, 'st-draft')
app.jinja_env.globals['TRANSACTION_STAGES'] = TRANSACTION_STAGES
app.jinja_env.globals['PAYMENT_STATES'] = PAYMENT_STATES
app.jinja_env.globals['AGREEMENT_TYPES'] = AGREEMENT_TYPES
app.jinja_env.globals['TRANSACTION_PERIODS'] = TRANSACTION_PERIODS
app.jinja_env.globals['VAT_RATE_DEFAULT'] = VAT_RATE_DEFAULT


# Columns the table can be ordered by. Money and balances are worked out per
# record rather than held in a column, so they are sorted in the same pass
# that renders them rather than by the database.
TRANSACTION_SORTS = {
    'reference':   lambda t: (t.reference or '').lower(),
    'address':     lambda t: (t.property.address if t.property else '').lower(),
    'client':      lambda t: (t.client or '').lower(),
    'counterparty': lambda t: (t.counterparty or '').lower(),
    'type':        lambda t: (t.transaction_type or '').lower(),
    'fee_earner':  lambda t: (fee_earner_name(t.fee_earner_id, t.fee_earner) or '').lower(),
    'status':      lambda t: (t.status or '').lower(),
    'value':       lambda t: t.commission_basis,
    'fee':         lambda t: (t.fee_percent or 0.0) if t.fee_type != 'Fixed' else (t.fixed_fee or 0.0),
    'commission':  lambda t: t.net_commission,
    'vat':         lambda t: t.vat_amount,
    'invoice':     lambda t: t.total_invoice,
    'received':    lambda t: t.commission_received,
    'outstanding': lambda t: t.outstanding,
    'invoice_date':     lambda t: t.invoice_date or date.min,
    'payment_due_date': lambda t: t.payment_due_date or date.min,
    'completion_date':  lambda t: t.completion_date or date.min,
}


def _transaction_filters(rows, args):
    """Narrow the list to what was asked for. Every filter is applied here."""
    q = (args.get('q') or '').strip().lower()
    if q:
        def hit(t):
            fields = [t.reference, t.client, t.counterparty, t.tenant,
                      t.purchaser, t.vendor, t.landlord, t.invoice_number,
                      t.property.address if t.property else None,
                      t.property.postcode if t.property else None]
            return any(q in (v or '').lower() for v in fields)
        rows = [t for t in rows if hit(t)]
    # 'Capital' and 'Leasehold' are the words this field used to take. BOTH
    # sides are put into today's vocabulary before they are compared, because
    # either side can still be carrying an old one: a bookmark or a saved link
    # supplies ?type=Capital, and a row written before the rename, or brought
    # in by an import, still reads 'Leasehold'. Mapping only the query would
    # stop those rows matching anything at all — which is how the dead values
    # went unnoticed in the first place.
    def _kind(value):
        text = str(value or '').strip()
        return LEGACY_KINDS.get(text, text)

    for key, get in (('type', lambda t: _kind(t.transaction_type)),
                     ('status', lambda t: t.status),
                     ('fee_earner_id', lambda t: t.fee_earner_id),
                     ('client', lambda t: t.owner_display)):
        want = (args.get(key) or '').strip()
        if key == 'type':
            want = _kind(want)
        if want:
            # Compared as text, because a fee earner is an id and a status is
            # a word, and both arrive from the query string as strings.
            rows = [t for t in rows if str(get(t) or '') == want]
    prop_id = (args.get('property') or '').strip()
    if prop_id.isdigit():
        rows = [t for t in rows if t.property_id == int(prop_id)]
    # Clicking a chart segment asks for exactly what that segment counted, so
    # the same stage and period rules are used rather than an approximation.
    stage, bucket = (args.get('stage') or '').strip(), (args.get('bucket') or '').strip()
    if stage and bucket:
        period = args.get('period') if args.get('period') in dict(TRANSACTION_PERIODS) else 'month'
        picker = expected_stage if args.get('view') == 'expected' else count_stage
        dater = expected_date if args.get('view') == 'expected' else count_date

        def in_segment(t):
            got = picker(t)
            if got != stage:
                return False
            when = dater(t, got)
            b = _bucket_of(when, period) if when else None
            return bool(b) and bucket_key_text(b[0], period) == bucket
        rows = [t for t in rows if in_segment(t)]

    frm, to = _parse_date(args.get('from')), _parse_date(args.get('to'))
    if frm or to:
        def when(t):
            return t.completion_date or t.invoice_date or t.transaction_date
        rows = [t for t in rows
                if when(t) and (not frm or when(t) >= frm) and (not to or when(t) <= to)]
    return rows


@app.route('/transactions')
def transactions_list():
    """The Transactions page: the firm's figures, then the detail behind them.

    The dashboard is worked out from every transaction that counts, so it
    reports the whole book. The table below shows whatever the filters ask
    for — narrowing the table never changes the figures above it.
    """
    # Read the book once. Everything below works from this one list, so the
    # cards, the chart and the table can never disagree with each other.
    everyone = Transaction.query.options(
        db.joinedload(Transaction.payments),
        db.joinedload(Transaction.property)).all()
    rows = [t for t in everyone if t.counts_towards_totals]
    dash = transaction_dashboard(rows)
    dash['excluded_count'] = len(everyone) - len(rows)
    extras = transaction_extras(rows, everyone)

    # The chart answers the filters; the cards above stay firm-wide, so the
    # summary always reports the whole book however the chart is narrowed.
    chart_args = {k: v for k, v in request.args.items()
                  if k not in ('stage', 'bucket', 'sort', 'dir')}
    chart_rows = _transaction_filters(rows, chart_args)
    chart_everyone = _transaction_filters(everyone, chart_args)
    chart = transaction_chart(chart_rows, request.args.get('period', 'month'),
                              request.args.get('view', 'expected'),
                              everyone=chart_everyone)
    filtered = any(chart_args.get(k) for k in
                   ('q', 'type', 'status', 'fee_earner_id', 'client', 'property', 'from', 'to'))

    # Archived and fallen-through transactions are outside the figures, but
    # somebody still has to be able to find them.
    show_all = request.args.get('status') in TRANSACTION_EXCLUDED \
        or request.args.get('show') == 'all'
    listed = everyone if show_all else rows

    listed = _transaction_filters(listed, request.args)
    sort = request.args.get('sort') or 'completion_date'
    direction = 'asc' if request.args.get('dir') == 'asc' else 'desc'
    key = TRANSACTION_SORTS.get(sort) or TRANSACTION_SORTS['completion_date']
    listed = sorted(listed, key=key, reverse=(direction == 'desc'))

    return render_template(
        'transactions/list.html',
        transactions=listed, dash=dash, chart=chart, extras=extras,
        view=chart['view'], views=TRANSACTION_VIEWS, filtered=filtered,
        segment=(request.args.get('stage'), request.args.get('bucket')),
        sort=sort, dir=direction, args=request.args, today=date.today(),

        # The owners the list actually shows, so filtering by one finds
        # the rows it is sitting beside.
        clients=sorted({t.owner_display for t in everyone
                        if t.owner_display}),
        properties=Property.query.order_by(Property.address).all(),
        listed_totals={
            'count': len(listed),
            'commission': round(sum(t.net_commission for t in listed
                                    if t.counts_towards_totals), 2),
            'received': round(sum(t.commission_received for t in listed
                                  if t.counts_towards_totals), 2),
            'outstanding': round(sum(t.outstanding for t in listed
                                     if t.is_billed), 2),
        })


@app.route('/transactions/targets', methods=['GET', 'POST'])
@requires('edit')
def transaction_targets():
    """Set what the office is aiming to bill, month by month and year by year.

    A quarter with no figure of its own is added up from its months, so most
    offices only need to fill in the monthly column.
    """
    year = request.args.get('year', type=int) or date.today().year
    if request.method == 'POST':
        year = request.form.get('year', type=int) or year
        saved = cleared = 0
        for kind, keys in (('month', [f'{year}-{m:02d}' for m in range(1, 13)]),
                           ('quarter', [f'{year}-Q{q}' for q in range(1, 5)]),
                           ('year', [str(year)])):
            for key in keys:
                field = f'{kind}:{key}'
                if field not in request.form:
                    continue
                amount = _fnum(request.form.get(field))
                existing = CommissionTarget.query.filter_by(
                    period_type=kind, period_key=key).first()
                if amount is None or amount < 0:
                    if existing:
                        db.session.delete(existing)
                        cleared += 1
                    continue
                if existing:
                    existing.amount = float(amount)
                    existing.set_by = getattr(current_user, 'username', None)
                    existing.set_at = datetime.utcnow()
                else:
                    db.session.add(CommissionTarget(
                        period_type=kind, period_key=key, amount=float(amount),
                        set_by=getattr(current_user, 'username', None)))
                saved += 1
        db.session.commit()
        audit('edit', entity='CommissionTarget', entity_id=year,
              detail=f'{saved} set, {cleared} cleared')
        flash(f'Targets saved for {year}.', 'success')
        return redirect(url_for('transaction_targets', year=year))

    held = {f'{t.period_type}:{t.period_key}': t.amount for t in
            CommissionTarget.query.filter(
                CommissionTarget.period_key.startswith(str(year))).all()}
    months = [{'key': f'{year}-{m:02d}',
               'label': date(year, m, 1).strftime('%B'),
               'amount': held.get(f'month:{year}-{m:02d}'),
               'quarter': (m - 1) // 3 + 1} for m in range(1, 13)]
    quarters = []
    for q in range(1, 5):
        own = held.get(f'quarter:{year}-Q{q}')
        from_months = [m['amount'] for m in months if m['quarter'] == q and m['amount']]
        quarters.append({'key': f'{year}-Q{q}', 'label': f'Quarter {q}', 'amount': own,
                         'from_months': round(sum(from_months), 2) if from_months else None})
    entered = [m['amount'] for m in months if m['amount']]
    return render_template(
        'transactions/targets.html', year=year, months=months, quarters=quarters,
        year_target=held.get(f'year:{year}'),
        months_total=round(sum(entered), 2) if entered else None,
        years=range(date.today().year - 2, date.today().year + 3))


@app.route('/transactions/<int:id>')
def transaction_detail(id):
    """One transaction, on its own page, with the list left behind."""
    t = Transaction.query.get_or_404(id)
    history = AuditLog.query.filter_by(entity='Transaction', entity_id=str(id)) \
        .order_by(AuditLog.at.desc()).limit(30).all()
    return render_template(
        'transactions/detail.html', t=t, today=date.today(), history=history,
        payments=sorted(t.payments, key=lambda p: p.received_on or date.min,
                        reverse=True),
        documents=sorted(t.documents, key=lambda d: d.uploaded_at or datetime.min,
                         reverse=True),
        properties=Property.query.order_by(Property.address).all(),
        projects=Project.query.order_by(Project.name).all())


@app.route('/transactions/<int:id>/save', methods=['POST'])
@requires('edit')
def transaction_save(id):
    """Save the transaction page. Only the fields the page sent are written."""
    t = Transaction.query.get_or_404(id)
    form = request.form

    agreement = (form.get('agreement_type') or '').strip()
    if agreement and agreement not in AGREEMENT_TYPES:
        flash(f'"{agreement}" is not an agreement type, so it was not saved.', 'error')
        form = {k: v for k, v in form.items() if k != 'agreement_type'}

    status = (form.get('status') or '').strip()
    if status and status not in TRANSACTION_STATUSES:
        flash(f'"{status}" is not a transaction status, so it was not saved.', 'error')
        form = {k: v for k, v in form.items() if k != 'status'}

    if 'property_id' in form and (form.get('property_id') or '').isdigit():
        t.property_id = int(form['property_id'])
    if 'project_id' in form:
        pid = (form.get('project_id') or '').strip()
        t.project_id = int(pid) if pid.isdigit() else None

    # The instruction carries the property, so a transaction filed against one
    # takes its property from there. Both were set from the form and could
    # disagree: a transaction could name one property while its instruction
    # was about another, and the record then said two different things about
    # the same deal. The page no longer offers the property where there is an
    # instruction, and this is what makes it so for anything already saved.
    if t.project_id:
        linked = Project.query.get(t.project_id)
        if linked is not None and linked.property_id:
            t.property_id = linked.property_id

    before = (t.status, t.completion_date, t.net_commission)
    was_project = t.project_id
    apply_form_fields(t, form, TRANSACTION_FIELDS)
    # Moved to another instruction, the owner goes with it -- but only where
    # the one on the deal was inherited rather than chosen. An owner somebody
    # picked for this deal is theirs to change.
    if t.project_id != was_project:
        link = current_org_link(owner_role_for(t), transaction_id=t.id)
        if link is not None and (link.notes or '').startswith('Taken from the'):
            db.session.delete(link)
            db.session.flush()
        inherit_party_from_project(t)
    # The break switch, for the same reason the listing switches are handled
    # apart: an unticked box sends nothing, so the page says once that it owns
    # the field and the save reads it only then.
    if '_break_switch' in form:
        t.no_break = _fbool(form.get('no_break'))
    # The instruction settles the kind, so a save can never leave the stored
    # word disagreeing with it.
    _apply_transaction_kind(t)
    if not t.reference:
        t.reference = next_transaction_reference()
    db.session.commit()

    changed = []
    if before[0] != t.status:
        changed.append(f'status {before[0]} to {t.status}')
    if before[1] != t.completion_date:
        changed.append('completion date')
    if before[2] != t.net_commission:
        changed.append('commission')
    audit('edit', entity='Transaction', entity_id=t.id,
          detail='; '.join(changed) or 'details')
    flash('Transaction saved.', 'success')
    return redirect(url_for('transaction_detail', id=t.id))


@app.route('/transactions/<int:id>/payments', methods=['POST'])
@requires('edit')
def transaction_payment_add(id):
    """Record money received. Each payment is its own row, counted once."""
    t = Transaction.query.get_or_404(id)
    amount = _fnum(request.form.get('amount'))
    if not amount or amount <= 0:
        flash('Enter the amount received before saving the payment.', 'error')
        return redirect(url_for('transaction_detail', id=id))
    db.session.add(TransactionPayment(
        transaction_id=t.id, amount=round(float(amount), 2),
        received_on=_parse_date(request.form.get('received_on')) or date.today(),
        method=_ftext(request.form.get('method')),
        reference=_ftext(request.form.get('reference')),
        note=_ftext(request.form.get('note')),
        recorded_by=getattr(current_user, 'username', None)))
    db.session.commit()
    audit('create', entity='Transaction', entity_id=t.id,
          detail=f'payment of {money_gbp(amount)} recorded')
    flash(f'Payment of {money_gbp(amount)} recorded.', 'success')
    return redirect(url_for('transaction_detail', id=id))


@app.route('/transactions/<int:id>/payments/<int:pid>/delete', methods=['POST'])
@requires('delete')
def transaction_payment_delete(id, pid):
    p = TransactionPayment.query.filter_by(id=pid, transaction_id=id).first_or_404()
    amount = p.amount
    db.session.delete(p)
    db.session.commit()
    audit('delete', entity='Transaction', entity_id=id,
          detail=f'payment of {money_gbp(amount)} removed')
    flash('Payment removed.', 'success')
    return redirect(url_for('transaction_detail', id=id))


@app.route('/transactions/<int:id>/documents', methods=['POST'])
@requires('edit')
def transaction_document_add(id):
    t = Transaction.query.get_or_404(id)
    upload = request.files.get('document')
    if not upload or not upload.filename:
        flash('Choose a file to upload.', 'error')
        return redirect(url_for('transaction_detail', id=id))
    blob = upload.read()
    if len(blob) > MAX_UPLOAD_BYTES:
        flash('That file is too large to store against a transaction.', 'error')
        return redirect(url_for('transaction_detail', id=id))
    db.session.add(TransactionDocument(
        transaction_id=t.id, filename=_clean_filename(upload.filename, 'document'),
        size=len(blob), data=blob,
        kind=_ftext(request.form.get('kind')) or 'Document',
        uploaded_by=getattr(current_user, 'username', None)))
    db.session.commit()
    audit('create', entity='Transaction', entity_id=t.id, detail='document uploaded')
    flash('Document uploaded.', 'success')
    return redirect(url_for('transaction_detail', id=id))


@app.route('/transactions/<int:id>/documents/<int:did>')
def transaction_document_download(id, did):
    d = TransactionDocument.query.filter_by(id=did, transaction_id=id).first_or_404()
    audit('export', entity='Transaction', entity_id=id,
          detail=f'downloaded {d.filename}')
    from flask import send_file
    import io as _io
    return send_file(_io.BytesIO(d.data or b''), as_attachment=True,
                     download_name=d.filename or 'document')


@app.route('/transactions/<int:id>/documents/<int:did>/delete', methods=['POST'])
@requires('delete')
def transaction_document_delete(id, did):
    d = TransactionDocument.query.filter_by(id=did, transaction_id=id).first_or_404()
    name = d.filename
    db.session.delete(d)
    db.session.commit()
    audit('delete', entity='Transaction', entity_id=id, detail=f'removed {name}')
    flash('Document removed.', 'success')
    return redirect(url_for('transaction_detail', id=id))


def link_owner_from_project(transaction, project):
    """Attach the landlord or the seller from the instruction, once.

    The instruction already records who we act for. Making somebody search for
    them again on the transaction — and pick them out of a list they are
    already on — is asking a question the CRM can answer itself.

    Only the owner side is filled: an instruction knows whose property it is,
    and does not know who will take it. Only when nothing is linked already,
    so it can never overwrite a choice somebody has made. And only where that
    person belongs to an organisation, because the link is to a company; where
    they do not, their name is written into the text field instead and the
    record still reads correctly.
    """
    if transaction is None or project is None:
        return None
    role = 'Seller' if project.is_sale else 'Landlord'
    if current_org_link(role, transaction_id=transaction.id):
        return None                       # somebody has already chosen

    who = project.client_contact
    if who is None:
        return None

    if who.organisation_id:
        link = OrganisationRole(organisation_id=who.organisation_id, role=role,
                                transaction_id=transaction.id, contact_id=who.id)
        db.session.add(link)
        db.session.commit()
        return link

    # No company to link, so the name goes in the field the record already has.
    field = 'vendor' if project.is_sale else 'landlord'
    if not getattr(transaction, field, None):
        setattr(transaction, field, contact_label(who))
        db.session.commit()
    return None


def owner_role_for(transaction):
    """What the owner's side of this deal is called: Seller, or Landlord."""
    return 'Seller' if transaction.is_sale else 'Landlord'


def taker_role_for(transaction):
    """What the other side of this deal is called: Buyer, or Tenant."""
    return 'Buyer' if transaction.is_sale else 'Tenant'


def resolve_taker(transaction):
    """Who is taking the property: the tenant, or the buyer.

    The organisation linked in that role, then the name recorded as text.
    """
    if transaction is None:
        return None, ''
    link = current_org_link(taker_role_for(transaction),
                            transaction_id=transaction.id)
    if link is not None:
        return link.organisation, link.organisation.display_name
    return None, clean_invoice_text(transaction.counterparty)


def resolve_owner(transaction):
    """Who owns the property on this deal, and where that was read from.

    Looked for in the order of how closely it is tied to the deal: the
    organisation linked on the transaction itself, then the one linked on the
    instruction, then the one on the property. Failing all three, the names
    recorded as text -- the instruction's client, then whoever was typed on the
    transaction.

    Returns (organisation, name, source). Nothing is copied anywhere: the deal
    reads the owner from wherever it is recorded, so correcting it once
    corrects it everywhere it shows.
    """
    if transaction is None:
        return None, '', ''
    role = owner_role_for(transaction)

    link = current_org_link(role, transaction_id=transaction.id)
    if link is not None:
        return link.organisation, link.organisation.display_name, 'this deal'

    project = transaction.project
    if project is not None:
        link = current_org_link(role, project_id=project.id)
        if link is not None:
            return link.organisation, link.organisation.display_name, \
                'the instruction'

    if transaction.property_id:
        link = current_org_link(role, property_id=transaction.property_id)
        if link is not None:
            return link.organisation, link.organisation.display_name, \
                'the property'

    if project is not None:
        who = getattr(project, 'client_contact', None)
        if who is not None:
            org = getattr(who, 'organisation', None)
            if org is not None:
                return org, org.display_name, 'the instruction'
            return None, who.full_name, 'the instruction'
        typed = clean_invoice_text(project.client or project.landlord_name)
        if typed:
            return None, typed, 'the instruction'

    typed = clean_invoice_text(
        (transaction.vendor if transaction.is_sale else transaction.landlord)
        or transaction.client)
    return None, typed, 'this deal' if typed else ''


def inherit_party_from_project(transaction, project=None):
    """Link the owner onto the deal from wherever the CRM already knows them.

    The instruction records who the landlord or seller is, and so does the
    property. A transaction made against either is the same owner, so the link
    is inherited rather than left for somebody to make again -- which is what
    left the record saying a name had been matched when it was actually known.

    Looked for on the instruction first, then the property, then the
    instruction's client contact. Only the owner's side, and only where
    nothing is linked on the deal already.
    """
    if transaction is None:
        return None
    project = project if project is not None else transaction.project
    role = owner_role_for(transaction)
    if current_org_link(role, transaction_id=transaction.id):
        return None

    org_id = contact_id = None

    if project is not None:
        link = current_org_link(role, project_id=project.id)
        if link is not None:
            org_id, contact_id = link.organisation_id, link.contact_id

    if org_id is None and transaction.property_id:
        link = current_org_link(role, property_id=transaction.property_id)
        if link is not None:
            org_id, contact_id = link.organisation_id, link.contact_id

    if org_id is None and project is not None:
        who = getattr(project, 'client_contact', None)
        if who is not None and who.organisation_id:
            org_id, contact_id = who.organisation_id, who.id

    if org_id is None:
        return None

    link = OrganisationRole(
        organisation_id=org_id, role=role,
        transaction_id=transaction.id, contact_id=contact_id,
        start_date=date.today(),
        notes='Taken from the instruction or the property when the deal was '
              'created.',
        created_by=getattr(current_user, 'username', None))
    db.session.add(link)
    return link


def suggested_party(transaction, role):
    """Who the instruction says this side of the deal is, if nobody is linked.

    Offered rather than written. A transaction recorded before the instruction
    was linked, or before this existed, should not have a relationship created
    behind somebody's back while they are reading the page — but nor should
    they have to search for a name the CRM is already holding.
    """
    if transaction is None or not transaction.project_id:
        return None
    project = transaction.project
    if project is None:
        return None
    if role != ('Seller' if project.is_sale else 'Landlord'):
        return None                       # the instruction knows the owner only
    if current_org_link(role, transaction_id=transaction.id):
        return None                       # already chosen
    who = project.client_contact
    if who is None or not who.organisation_id:
        return None                       # nothing that could be linked
    return who


app.jinja_env.globals['suggested_party'] = suggested_party


def project_transaction_defaults(project):
    """Everything a transaction can take from the instruction it belongs to.

    A project already records the property, its size, whether it is to let or
    for sale, the asking figure, who the client is and what the fee is. Asking
    for all of it again when a deal is recorded is how the same building ends
    up with two different floor areas. This reads it once, from the records
    that already hold it, and nothing is copied that the transaction can look
    up for itself.
    """
    if not project:
        return {}
    prop = project.property
    listing = (Listing.query.filter_by(project_id=project.id)
               .order_by(Listing.id).first())

    is_sale = project.is_sale
    asking = listing.listing_price if listing else None
    asking_unit = listing.listing_price_unit if listing else None

    # The size is the unit's where there is one, the building's otherwise —
    # a listing for a single floor is not the whole property.
    size = None
    if listing and getattr(listing, 'size', None):
        size = listing.size
    elif prop is not None:
        size = prop.size

    owner = project.client_display or (prop.client_display
                                       if prop is not None and hasattr(prop, 'client_display')
                                       else None)

    return {
        'project_id': project.id,
        'property_id': project.property_id,
        'address': prop.address if prop is not None else None,
        'postcode': prop.postcode if prop is not None else None,
        'unit': (listing.unit_name if listing else None),
        'size': size,
        'size_units': 'sq ft' if size else None,
        'reference': project.project_ref,
        'instruction_type': project.instruction_type,
        'transaction_type': 'Sale' if is_sale else 'Letting',
        'deal_kind': 'sale' if is_sale else 'letting',
        'owner_role': 'Seller' if is_sale else 'Landlord',
        'taker_role': 'Buyer' if is_sale else 'Tenant',
        'owner_name': owner,
        'owner_contact_id': project.client_contact_id,
        'owner_company': (project.client_contact.organisation.name
                          if project.client_contact
                          and project.client_contact.organisation else None),
        'value': asking if is_sale else None,
        'rent_pa': (asking if not is_sale and asking_unit in (None, 'pa') else None),
        'agreed_value': asking,
        'asking_display': (listing.display_price if listing else None),
        'fee_type': ('Fixed' if project.fee_fixed else
                     'Percentage' if project.fee_percent else None),
        'fee_percent': project.fee_percent,
        'fixed_fee': project.fee_fixed,
        'fee_earner_id': project.fee_earner_id,
        'landlord_name': project.landlord_name,
        'category': getattr(prop, 'website_category', None) if prop is not None else None,
        'residential_use': getattr(prop, 'residential_use', None) if prop is not None else None,
    }


@app.route('/api/projects/<int:id>/transaction-defaults')
def project_transaction_defaults_api(id):
    """What the form fills in when an instruction is chosen."""
    project = Project.query.get_or_404(id)
    return jsonify(project_transaction_defaults(project))


@app.route('/transactions/new', methods=['GET', 'POST'])
def transaction_new():
    properties = Property.query.order_by(Property.address).all()
    if request.method == 'POST':
        def parse_date(val):
            return datetime.strptime(val, '%Y-%m-%d').date() if val else None
        def parse_float(val):
            return float(val.replace(',', '')) if val and val.strip() else None

        # The instruction is what was chosen, and it carries the property and
        # the kind of deal with it. Both are read from it rather than taken on
        # trust from the form, so a letting instruction cannot be saved as a
        # sale by editing the request.
        project = None
        raw_project = request.form.get('project_id')
        if raw_project:
            project = Project.query.get(int(raw_project))
        defaults = project_transaction_defaults(project)

        property_id = defaults.get('property_id') or request.form.get('property_id')
        if not property_id:
            flash('Choose the instruction this transaction belongs to.', 'error')
            return redirect(url_for('transaction_new'))

        kind = transaction_kind(defaults.get('transaction_type')
                                or request.form.get('transaction_type'))
        if kind not in TRANSACTION_KINDS:
            kind = 'Letting'
        # The instruction has the final word. A To Let instruction cannot
        # produce a sale, whatever was posted.
        if project is not None and project.decides_deal_kind:
            kind = 'Sale' if project.is_sale else 'Letting'

        t = Transaction(
            project_id=project.id if project else None,
            property_id=property_id,
            transaction_type=kind,
            tenure_type=request.form.get('tenure_type'),
            transaction_date=parse_date(request.form.get('transaction_date')),
            value=parse_float(request.form.get('value')),
            vendor=request.form.get('vendor'),
            purchaser=request.form.get('purchaser'),
            landlord=request.form.get('landlord'),
            tenant=request.form.get('tenant'),
            lease_start=parse_date(request.form.get('lease_start')),
            lease_end=parse_date(request.form.get('lease_end')),
            rent_pa=parse_float(request.form.get('rent_pa')),
            break_clause=request.form.get('break_clause'),
            notes=request.form.get('notes'),
            description=request.form.get('description') or None,
            niy=parse_float(request.form.get('niy')),
            giy=parse_float(request.form.get('giy')),
            capital_rate_psf=parse_float(request.form.get('capital_rate_psf')),
            wault=parse_float(request.form.get('wault')),
            passing_income=parse_float(request.form.get('passing_income')),
            income_pct=parse_float(request.form.get('income_pct')),
            erv=parse_float(request.form.get('erv')),
            tenant_covenant=request.form.get('tenant_covenant') or None,
            written_analysis=request.form.get('written_analysis') or None,
            done_by=request.form.get('done_by') or 'CR',
            third_party_name=request.form.get('third_party_name') or None,
            part_or_floor=request.form.get('part_or_floor') or None,
            source=request.form.get('source') or None,
            source_contact=request.form.get('source_contact') or None,
            nda=bool(request.form.get('nda')),
            size_units=request.form.get('size_units') or None,
            size_basis=request.form.get('size_basis') or None,
            demise_description=request.form.get('demise_description') or None,
            incentive_years=parse_float(request.form.get('incentive_years')),
            headline_rate=parse_float(request.form.get('headline_rate')),
            headline_rate_unit=request.form.get('headline_rate_unit') or 'pa',
            net_rate=parse_float(request.form.get('net_rate')),
            next_break_date=parse_date(request.form.get('next_break_date')),
            no_break=bool(request.form.get('no_break')),
            next_review_date=parse_date(request.form.get('next_review_date')),
            no_review=bool(request.form.get('no_review')),
            review_type=request.form.get('review_type') or None,
            repair=request.form.get('repair') or None,
            alienation=request.form.get('alienation') or None,
            primary_use_class=request.form.get('primary_use_class') or None,
            lt_act=request.form.get('lt_act') or None,
            epc_rating=request.form.get('epc_rating') or None,
            fitted=request.form.get('fitted') or None,
        )
        db.session.add(t)
        db.session.commit()
        # The instruction already knows who the landlord or seller is, so the
        # deal inherits that link rather than being left to match a name.
        inherit_party_from_project(t, project)
        if not t.reference:
            t.reference = next_transaction_reference()
        if not t.status:
            t.status = 'Draft'
        db.session.commit()
        audit('create', entity='Transaction', entity_id=t.id, detail=t.reference)
        # Anybody chosen on the form is linked to the transaction, so the
        # record holds a relationship and not just a name.
        for field, role in (('landlord', 'Landlord'), ('tenant', 'Tenant'),
                            ('vendor', 'Seller'), ('purchaser', 'Buyer')):
            raw = (request.form.get(f'{field}_contact_id') or '').strip()
            if not raw.isdigit():
                continue
            who = Contact.query.get(int(raw))
            if who is None or not who.organisation_id:
                continue                    # no company, so the name stands alone
            if current_org_link(role, transaction_id=t.id):
                continue
            db.session.add(OrganisationRole(organisation_id=who.organisation_id,
                                            role=role, transaction_id=t.id,
                                            contact_id=who.id))
        db.session.commit()

        # And where the form named nobody, the instruction still knows whose
        # property it is.
        link_owner_from_project(t, project)
        flash('Transaction recorded. It now appears as a tenure on the property.', 'success')
        return redirect(url_for('transaction_detail', id=t.id))
    prop_id = request.args.get('property_id')
    project_id = request.args.get('project_id')
    # Only instructions that can produce a deal. A market appraisal has not
    # been won yet, and an archived one is finished with.
    projects = (Project.query
                .filter(Project.instruction_type.in_([INSTRUCTION_FOR_SALE,
                                                      INSTRUCTION_TO_LET]))
                .order_by(Project.name).all())
    return render_template('transactions/form.html', properties=properties,
                           projects=projects, prop_id=prop_id,
                           project_id=project_id, trans=None)


@app.route('/transactions/<int:id>/edit', methods=['GET', 'POST'])
def transaction_edit(id):
    """Kept so older links still work. Editing happens on the record itself,
    which is the one place the money can be changed and the one Save button."""
    return redirect(url_for('transaction_detail', id=id))


@app.route('/transactions/<int:id>/delete', methods=['POST'])
@requires('delete')
def transaction_delete(id):
    t = Transaction.query.get_or_404(id)
    prop_id = t.property_id
    db.session.delete(t)
    db.session.commit()
    flash('Transaction deleted.', 'info')
    return redirect(url_for('property_detail', id=prop_id))


# ── Projects ────────────────────────────────────────────────────────────────

def format_rent(price, unit=None):
    """An asking price written the same way everywhere: £18,500 per annum."""
    if not price:
        return 'Not provided'
    words = {'pa': ' per annum', 'pcm': ' per calendar month', 'sale': '', 'poa': ''}
    if unit == 'poa':
        return 'Price on application'
    return f"£{price:,.0f}{words.get(unit, ' per annum')}"


def format_size(size):
    """A floor area written the same way everywhere: 430 sq. ft."""
    if not size:
        return 'Not provided'
    return f'{size:,.0f} sq. ft.'


app.jinja_env.globals['format_rent'] = format_rent
app.jinja_env.globals['format_size'] = format_size


def project_row_summary(project):
    """What the Projects sidebar shows for one project.

    The asking price, size and photograph come from the project's website
    listing where there is one, and from the property itself otherwise.
    """
    listing = project.project_listings[0] if project.project_listings else None
    prop = project.property

    price = unit = size = None
    if listing:
        price, unit, size = listing.listing_price, listing.listing_price_unit, listing.size
    if not price and prop:
        price, unit = prop.listing_price, prop.listing_price_unit
    if not size and prop:
        size = prop.size

    photo = listing.photos[0] if (listing and listing.photos) else None
    address = ', '.join(b for b in ((prop.address if prop else None),
                                    (prop.postcode if prop else None)) if b)

    return {
        'project': project,
        'photo': photo,
        'type': project.instruction_type or '',
        'ref': project.project_ref or project.name,
        'address': address or 'No property linked',
        'rent': format_rent(price, unit),
        'size': format_size(size),
    }


@app.route('/projects')
def projects_list():
    q = request.args.get('q', '')
    status = request.args.get('status', '')
    etype = request.args.get('type', '')
    query = Project.query
    if q:
        query = query.filter(
            db.or_(Project.name.ilike(f'%{q}%'), Project.client.ilike(f'%{q}%'),
                   Project.project_ref.ilike(f'%{q}%'))
        )
    if status:
        query = query.filter(Project.status == status)
    if etype:
        query = query.filter(Project.instruction_type == etype)
    projects = query.order_by(Project.created_at.desc()).all()
    rows = [project_row_summary(p) for p in projects]
    return render_template('projects/list.html', projects=projects, rows=rows,
                           q=q, status=status, type_=etype)


def _upsert_client_contact(form):
    """Create/update a CRM contact from a project's client details so every
    client entered on a project automatically shows up in Contacts. Matches an
    existing contact by email, else by name, to avoid duplicates. Returns the
    Contact (not committed here — caller commits with the project)."""
    name = (form.get('client') or '').strip()
    if not name:
        return None
    email  = (form.get('client_email') or '').strip() or None
    phone  = (form.get('client_phone') or '').strip() or None
    mobile = (form.get('client_mobile') or '').strip() or None
    # A letting instruction's client is the landlord; otherwise a general client.
    target_type = ('Landlord' if (form.get('instruction_type') or '').strip() == INSTRUCTION_TO_LET
                   else 'Client')
    parts = name.split(' ', 1)
    first_name = parts[0] or name
    last_name  = parts[1] if len(parts) > 1 else '.'
    contact = None
    if email:
        contact = Contact.query.filter_by(email=email).first()
    if not contact:
        contact = Contact.query.filter(
            db.func.lower(Contact.first_name) == first_name.lower(),
            db.func.lower(Contact.last_name)  == last_name.lower(),
        ).first()
    if contact:
        if email  and not contact.email:  contact.email  = email
        if phone  and not contact.phone:  contact.phone  = phone
        if mobile and not contact.mobile: contact.mobile = mobile
        # Fill in a generic/blank type, and promote a Client → Landlord on a
        # letting, but never downgrade an existing Landlord/specific type.
        if contact.contact_type in (None, '', 'Enquiry', 'Prospect', 'Other') \
           or (target_type == 'Landlord' and contact.contact_type == 'Client'):
            contact.contact_type = target_type
    else:
        contact = Contact(
            first_name=first_name, last_name=last_name,
            email=email, phone=phone, mobile=mobile,
            contact_type=target_type,
        )
        db.session.add(contact)
    return contact


# ── CRM status + activity helpers ────────────────────────────────────────────
def _current_author():
    try:
        return current_user.username if current_user.is_authenticated else None
    except Exception:
        return None


def _parse_date(val):
    """Parse a yyyy-mm-dd form value into a date, or None."""
    val = (val or '').strip()
    try:
        return datetime.strptime(val, '%Y-%m-%d').date() if val else None
    except ValueError:
        return None


def _log_activity(kind, body=None, contact=None, organisation=None,
                  old_status=None, new_status=None):
    """Append an entry to a contact's / organisation's activity history."""
    act = ContactActivity(
        contact_id=contact.id if contact else None,
        organisation_id=organisation.id if organisation else None,
        kind=kind, body=body, old_status=old_status, new_status=new_status,
        author=_current_author())
    db.session.add(act)
    return act


def _apply_status(new_status, contact=None, organisation=None):
    """Set status on a contact or organisation; if it actually changed, record it
    in the activity history with the date. Returns True if changed."""
    if new_status not in CONTACT_STATUSES:
        return False
    target = contact or organisation
    old = getattr(target, 'status', None)
    if old == new_status:
        return False
    target.status = new_status
    _log_activity('status_change', contact=contact, organisation=organisation,
                  old_status=old, new_status=new_status,
                  body=f'Status changed from {old or "—"} to {new_status}')
    return True


@app.context_processor
def _inject_crm_constants():
    return {'CONTACT_STATUSES': CONTACT_STATUSES, 'ARCHIVED_STATUSES': ARCHIVED_STATUSES}


@app.route('/projects/new', methods=['GET', 'POST'])
@requires('create')
def project_new():
    properties = Property.query.order_by(Property.address).all()

    def render(v, errors=None):
        # A rejected form comes back holding the client that was chosen, not
        # just their id, so the selector still shows who it was.
        v = dict(v)
        chosen = _fcontact(v.get('client_contact_id'))
        v['client_contact'] = Contact.query.get(chosen) if chosen else None
        return render_template('projects/form.html', properties=properties,
                               project=None, v=v, errors=errors or {})

    if request.method == 'POST':
        form = request.form
        errors = _validate_project_form(form)
        if errors:
            # Nothing is written, and everything typed comes straight back.
            return render(form, errors)

        mode = form.get('property_mode', 'existing')
        if mode == 'existing':
            # A property chosen from the register is used as it stands — no
            # second copy is made of a property already on file.
            prop = Property.query.get(_fint(form.get('property_id')) or 0)
        else:
            prop = _find_or_create_property(form)   # reuses a matching address

        name = (form.get('name') or '').strip() or \
            f"{form.get('instruction_type') or 'Instruction'} — {prop.address if prop else ''}".strip(' —')

        p = Project(
            property_id=prop.id if prop else None,
            name=name,
            # Series comes from the instruction type; the number itself is
            # never taken from the form.
            project_ref=allocate_project_ref(form.get('instruction_type')),
            status=form.get('status') or 'Active',
            fee_earner_id=_fid(form.get('fee_earner_id')),
            client=_ftext(form.get('client')),
            landlord_name=_ftext(form.get('landlord_name')),
            instruction_date=_parse_date(form.get('instruction_date')),
            instruction_type=_ftext(form.get('instruction_type')),
            fee_percent=_fnum(form.get('fee_percent')),
            fee_fixed=_fnum(form.get('fee_fixed')),
            available_from=_parse_date(form.get('available_from')),
            next_call=_parse_date(form.get('next_call')),
            client_phone=_ftext(form.get('client_phone')),
            client_mobile=_ftext(form.get('client_mobile')),
            client_email=_ftext(form.get('client_email')),
            key_contact=_ftext(form.get('key_contact')),
            location_description=_ftext(form.get('location_description')),
            notes=_ftext(form.get('notes')),
        )
        db.session.add(p)
        _upsert_client_contact(form)     # matches an existing contact first
        db.session.flush()

        _new_project_listing(p, prop, form)
        db.session.commit()
        audit('create', entity='Project', entity_id=p.id, detail=p.instruction_type)
        flash('Project created.', 'success')
        return redirect(url_for('project_detail', id=p.id))

    # A fresh form, or one opened from a property page.
    start = {'status': 'Active', 'property_mode': 'existing',
             'property_id': request.args.get('property_id') or ''}
    return render(start)


# What an instruction can be. Anything else on an older record is left alone
# and flagged on screen for someone to look at, never rewritten quietly.
INSTRUCTION_TYPES = ['For Sale – Available', 'To Let – Available',
                     'Market Appraisal', 'Prospect', 'Archived']

# The two that put a property on the market. Used where the CRM needs to know
# whether an instruction is a sale or a letting, rather than just its label.
INSTRUCTION_FOR_SALE = INSTRUCTION_TYPES[0]
INSTRUCTION_TO_LET = INSTRUCTION_TYPES[1]
INSTRUCTION_APPRAISAL = INSTRUCTION_TYPES[2]
app.jinja_env.globals['INSTRUCTION_FOR_SALE'] = INSTRUCTION_FOR_SALE
app.jinja_env.globals['INSTRUCTION_TO_LET'] = INSTRUCTION_TO_LET
app.jinja_env.globals['INSTRUCTION_APPRAISAL'] = INSTRUCTION_APPRAISAL
app.jinja_env.globals['INSTRUCTION_TYPES'] = INSTRUCTION_TYPES


# Every project reference opens with this, then the series letter, then the
# number within that series: CR-L001, CR-S001, CR-MA001.
PROJECT_REF_PREFIX = 'CR-'

# Reference series. One sequence per kind of instruction, so a letting and a
# sale never share a number and each counts up on its own.
PROJECT_REF_SERIES = {
    'letting':   'L',
    'sale':      'S',
    'appraisal': 'MA',
    'prospect':  'P',
    'archived':  'A',
}

# The labels that predate the current INSTRUCTION_TYPES list and still sit on
# older records. Kept so the clean-up files those projects correctly rather
# than sweeping them into the fallback series.
_LEGACY_INSTRUCTION_SERIES = {
    'letting': 'letting', 'to let': 'letting', 'let': 'letting',
    'sale': 'sale', 'for sale': 'sale', 'sold': 'sale',
    'appraisal': 'appraisal', 'valuation': 'appraisal',
    'prospect': 'prospect', 'archived': 'archived', 'archive': 'archived',
}


def project_ref_series(instruction_type):
    """Which reference series an instruction belongs in.

    Returns the series key, e.g. 'letting'. A blank or unrecognised type counts
    as a prospect: that is the series for a record which is not yet a real
    instruction, and it keeps every project numbered rather than leaving some
    with nothing.
    """
    value = (instruction_type or '').strip()
    if value == INSTRUCTION_TO_LET:
        return 'letting'
    if value == INSTRUCTION_FOR_SALE:
        return 'sale'
    if value == INSTRUCTION_APPRAISAL:
        return 'appraisal'
    if value == 'Prospect':
        return 'prospect'
    if value == 'Archived':
        return 'archived'

    low = value.lower()
    if low in _LEGACY_INSTRUCTION_SERIES:
        return _LEGACY_INSTRUCTION_SERIES[low]
    for word, series in (('for sale', 'sale'), ('sale', 'sale'),
                         ('let', 'letting'), ('apprais', 'appraisal'),
                         ('valuation', 'appraisal'), ('prospect', 'prospect'),
                         ('archiv', 'archived')):
        if word in low:
            return series
    return 'prospect'


def format_project_ref(series, number):
    """Build a reference from its series and number, e.g. ('sale', 4) -> CR-S004.

    The one place the shape of a reference is decided, so the allocator and the
    one-off clean-up cannot drift apart.
    """
    return f'{PROJECT_REF_PREFIX}{PROJECT_REF_SERIES[series]}{number:03d}'


def instruction_type_ok(value, existing=None):
    """Whether an instruction type may be saved.

    One of the three, or blank, or the value already on the record — so a
    legacy instruction can be saved without being forced onto the new list.
    """
    value = (value or '').strip()
    return (not value) or value in INSTRUCTION_TYPES or value == (existing or '')


def project_form_values(project):
    """A project's fields as plain form values.

    The record boxes are shared between the Project Overview and the New
    Project page, so both hand them the same shape — a project's values, or
    a rejected submission being sent back for correction.
    """
    if project is None:
        return {'status': 'Active', 'property_mode': 'existing'}

    def d(val):
        return val.isoformat() if val else ''

    return {
        'name': project.name or '', 'project_ref': project.project_ref or '',
        'client': project.client or '', 'landlord_name': project.landlord_name or '',
        'status': project.status or 'Active',
        'instruction_type': project.instruction_type or '',
        'instruction_date': d(project.instruction_date),
        'available_from': d(project.available_from),
        'next_call': d(project.next_call),
        'fee_earner': project.fee_earner or '',
        'fee_earner_id': project.fee_earner_id or '',
        'client_contact_id': project.client_contact_id or '',
        'client_contact': (Contact.query.get(project.client_contact_id)
                           if project.client_contact_id else None),
        'fee_percent': project.fee_percent or '', 'fee_fixed': project.fee_fixed or '',
        'key_contact': project.key_contact or '',
        'client_phone': project.client_phone or '', 'client_mobile': project.client_mobile or '',
        'client_email': project.client_email or '',
        'location_description': project.location_description or '',
        'notes': project.notes or '',
        'property_id': project.property_id or '',
        'property_mode': 'existing',
    }


app.jinja_env.globals['project_form_values'] = project_form_values


def _validate_project_form(form):
    """What is missing or wrong on a new project, keyed by field."""
    errors = {}
    if not (form.get('instruction_type') or '').strip():
        errors['instruction_type'] = 'Choose what kind of instruction this is.'
    elif not instruction_type_ok(form.get('instruction_type')):
        errors['instruction_type'] = 'Choose one of: ' + ', '.join(INSTRUCTION_TYPES) + '.'

    if form.get('property_mode', 'existing') == 'existing':
        prop = Property.query.get(_fint(form.get('property_id')) or 0)
        if prop is None:
            errors['property_id'] = ('Choose a property from the register, or switch to '
                                     '“Add a new one”.')
    else:
        if not (form.get('address') or '').strip():
            errors['address'] = 'A new property needs an address.'
        if not (form.get('postcode') or '').strip():
            errors['postcode'] = 'A new property needs a postcode.'

    email = (form.get('client_email') or '').strip()
    if email and '@' not in email:
        errors['client_email'] = 'That does not look like an email address.'
    return errors


def _new_project_listing(project, prop, form):
    """Create the website listing for a brand new project, if one is wanted.

    Only made when an asking price is given or a publishing option is ticked —
    otherwise the project starts without one, exactly as before, and a listing
    can be added later from the Project Overview.
    """
    price = _fnum(form.get('listing_price'))
    to_web = form.get('publish_website') == '1'
    to_zoopla = form.get('publish_zoopla') == '1'
    photos = [f for f in request.files.getlist('photos') if f and f.filename]
    if not (price or to_web or to_zoopla or photos):
        return None

    listing = Listing(project_id=project.id, property_id=prop.id if prop else None)
    if price:
        listing.listing_price = price
        listing.listing_price_unit = form.get('listing_price_unit') or 'pa'
    # Publishing happens only where it was actually asked for.
    if to_web:
        listing.website_listed = True
        listing.website_published_at = datetime.utcnow()
    if to_zoopla:
        listing.zoopla_listed = True
        listing.zoopla_published_at = datetime.utcnow()
    db.session.add(listing)
    db.session.flush()

    for position, f in enumerate(photos):
        ok, why = _read_image_upload(f)
        if not ok:
            flash(f'{f.filename} {why}', 'warning')
            continue
        data, mime, name = ok
        db.session.add(ListingPhoto(
            listing_id=listing.id, file_data=data, filename=name, file_mime=mime,
            file_size=len(data), sort_order=position,   # kept in the order chosen
        ))
    if to_web or to_zoopla:
        audit('publish', entity='Listing', entity_id=listing.id,
              detail=','.join(t for t, on in (('website', to_web), ('zoopla', to_zoopla)) if on))
    return listing


@app.route('/projects/<int:id>')
def project_detail(id):
    project = Project.query.get_or_404(id)
    matches = match_contacts_to_property(project.property) if project.property else []
    registered_ids = {pa.contact_id: pa for pa in project.applicants} if hasattr(project, 'applicants') else {}
    enquiries = Enquiry.query.filter_by(project_id=id).order_by(Enquiry.created_at.desc()).all()
    activity = []
    for n in (project.project_notes or []):
        activity.append({'type':'note','date':n.created_at,'author':n.author,'body':n.content})
    for e in enquiries:
        activity.append({'type':'enquiry','date':e.created_at,
                         'author':e.contact.full_name if e.contact else 'Website',
                         'body':e.subject,'notes':e.notes or ''})
    activity.sort(key=lambda x: x['date'], reverse=True)

    # One timeline for the Notes panel: the project's notes and its to-do tasks
    # together, newest first. Both are read from their own tables — nothing is
    # copied, so editing or completing a task shows through here immediately.
    floor = datetime.min
    notes_timeline = [{'kind': 'note', 'at': n.created_at or floor, 'author': n.author,
                       'body': n.content, 'id': n.id} for n in (project.project_notes or [])]
    notes_timeline += [{'kind': 'task', 'at': t.created_at or floor, 'author': t.created_by,
                        'body': t.title, 'id': t.id, 'completed': t.completed,
                        'due': t.due_date} for t in (project.tasks or [])]
    notes_timeline.sort(key=lambda x: x['at'], reverse=True)

    listing = project.project_listings[0] if project.project_listings else None
    pub = listing_publish_state(listing) if listing else None

    return render_template('projects/detail.html', project=project,
                           folder_labels=FOLDER_LABELS, today=date.today(),
                           matches=matches, registered_ids=registered_ids,
                           activity=activity, enquiries=enquiries,
                           properties=Property.query.order_by(Property.address).all(),
                           all_contacts=Contact.query.order_by(Contact.last_name,
                                                               Contact.first_name).all(),
                           notes_timeline=notes_timeline, pub=pub)


# Whether a posted form carried the marketing section. Presence of any one of
# these means the listing fields were on screen and should be saved with the
# rest; their absence means this form did not show them and they are left
# alone, exactly as every other partial save on these pages behaves.
# Names that exist on both records. Where the marketing section is on screen,
# the field shown is the listing's, so the project's copy is not touched.
LISTING_OWNED = ('location_description',)

LISTING_FORM_KEYS = (
    'strapline', 'key_terms', 'blurb', 'location_description', 'listing_price',
    'listing_price_unit', 'price_display', 'sale_price', 'sale_price_display',
    'service_charge', 'rateable_value', 'epc_band', 'website_listed',
    'listing_status', 'website_category', 'set_as_to_let', 'set_as_for_sale',
    'specification', 'accommodation_text', 'use_class', 'lease_type',
)


@app.route('/projects/<int:id>/edit', methods=['GET', 'POST'])
@requires('edit')
def project_edit(id):
    project = Project.query.get_or_404(id)
    properties = Property.query.order_by(Property.address).all()
    if request.method == 'POST':
        # Presence-guarded: the Project Overview is editable in place and posts
        # only the fields on screen, so a save must not blank the others.
        was_named = project.name
        was_type = project.instruction_type
        was_client = project.client_contact_id
        if 'instruction_type' in request.form and not instruction_type_ok(
                request.form.get('instruction_type'), was_type):
            flash('Choose one of: ' + ', '.join(INSTRUCTION_TYPES) + '.', 'warning')
            return _back_to('project_detail', id=project.id)
        # One name lives on both records: location_description. When the
        # marketing section is on the form, that field on screen is the
        # listing's, so the project's own copy is left alone rather than being
        # quietly overwritten with the website's wording.
        fields = PROJECT_FIELDS
        listing_present = any(k in request.form for k in LISTING_FORM_KEYS)
        if listing_present:
            fields = [f for f in PROJECT_FIELDS if f[1] not in LISTING_OWNED]
        apply_form_fields(project, request.form, fields)
        if not (project.name or '').strip():
            project.name = was_named          # a project is never left nameless
        if 'property_id' in request.form:
            raw = request.form.get('property_id')
            project.property_id = int(raw) if raw else None
        if any(k in request.form for k in ('client', 'client_email', 'client_phone', 'client_mobile')):
            _upsert_client_contact(request.form)   # keep CRM in sync with client details

        # The marketing fields — strapline, key terms, description, location,
        # rent, service charge, the website and portal switches — live on the
        # instruction's listing. They are edited on this same page, so one Save
        # has to save them too. Before this, they sat in a second form with its
        # own button and the main Save silently discarded every marketing edit.
        listing = (project.project_listings[0]
                   if getattr(project, 'project_listings', None) else None)
        if listing is not None and any(k in request.form for k in LISTING_FORM_KEYS):
            _save_listing_from_form(request.form, listing)

        db.session.commit()
        if project.instruction_type != was_type:
            audit('edit', entity='Project', entity_id=project.id,
                  detail=f'instruction type {was_type or "none"} to {project.instruction_type or "none"}')
        # Who an instruction is for matters, so a change of client is recorded
        # by name rather than only by id.
        if project.client_contact_id != was_client:
            audit('edit', entity='Project', entity_id=project.id,
                  detail='client {} to {}'.format(
                      contact_label(Contact.query.get(was_client)) if was_client else 'none',
                      contact_label(Contact.query.get(project.client_contact_id))
                      if project.client_contact_id else 'none'))
        flash('Project updated.', 'success')
        return _back_to('project_detail', id=project.id)
    return render_template('projects/form.html', properties=properties, project=project,
                           v=project_form_values(project), errors={})


# ── Offers ──────────────────────────────────────────────────────────────────

def _offer_from_form(offer, form):
    """Read an offer off its form. Nothing here is a copy of the instruction:
    the property, the landlord and the client are read from it when needed."""
    offer.contact_id       = _fint(form.get('contact_id'))
    offer.amount           = _fnum(form.get('amount'))
    offer.amount_unit      = (form.get('amount_unit') or 'pa').strip() or 'pa'
    offer.lease_years      = _fnum(form.get('lease_years'))
    offer.break_clause     = _ftext(form.get('break_clause'))
    offer.start_date       = _parse_date(form.get('start_date'))
    offer.rent_free_months = _fnum(form.get('rent_free_months'))
    offer.deposit          = _fnum(form.get('deposit'))
    offer.conditions       = _ftext(form.get('conditions'))
    offer.received_date    = _parse_date(form.get('received_date')) or date.today()
    status = (form.get('status') or '').strip()
    offer.status = status if status in OFFER_STATUSES else (offer.status or 'Submitted')
    return offer


@app.route('/projects/<int:id>/offers/add', methods=['POST'])
@requires('create')
def offer_add(id):
    project = Project.query.get_or_404(id)
    offer = _offer_from_form(Offer(project_id=project.id,
                                   created_by=getattr(current_user, 'username', None)),
                             request.form)
    if not offer.amount:
        flash('An offer needs a figure.', 'error')
        return _back_to('project_detail', id=id)
    db.session.add(offer)
    db.session.commit()
    audit('create', entity='Offer', entity_id=offer.id,
          detail=f'{offer.display_amount} on {project.name}')
    flash('Offer recorded.', 'success')
    return _back_to('project_detail', id=id)


@app.route('/offers/<int:id>/save', methods=['POST'])
@requires('edit')
def offer_save(id):
    offer = Offer.query.get_or_404(id)
    was = offer.status
    _offer_from_form(offer, request.form)
    db.session.commit()
    audit('edit', entity='Offer', entity_id=offer.id,
          detail=f'{was} to {offer.status}' if was != offer.status else 'details')
    flash('Offer updated.', 'success')
    return _back_to('project_detail', id=offer.project_id)


@app.route('/offers/<int:id>/delete', methods=['POST'])
@requires('delete')
def offer_delete(id):
    offer = Offer.query.get_or_404(id)
    project_id = offer.project_id
    db.session.delete(offer)
    db.session.commit()
    audit('delete', entity='Offer', entity_id=id)
    flash('Offer removed.', 'success')
    return _back_to('project_detail', id=project_id)


@app.route('/offers/<int:id>/transaction', methods=['POST'])
@requires('create')
def offer_to_transaction(id):
    """Turn an accepted offer into a transaction, without typing it again.

    Everything the transaction needs is already on the offer or on the
    instruction behind it: the property, the two sides, the rent or the price,
    the term, the break and the rent-free period. The two records are joined
    afterwards, so the offer knows what became of it and cannot be turned into
    a second transaction by pressing the button twice.
    """
    offer = Offer.query.get_or_404(id)
    project = offer.project

    if offer.status != 'Accepted':
        flash('Only an accepted offer becomes a transaction. Mark it accepted '
              'first.', 'warning')
        return _back_to('project_detail', id=offer.project_id)
    if offer.transaction_id:
        flash('That offer is already on a transaction.', 'warning')
        return redirect(url_for('transaction_detail', id=offer.transaction_id))
    if project is None or not project.property_id:
        flash('The instruction has no property on it, so there is nothing to '
              'record the transaction against.', 'error')
        return _back_to('project_detail', id=offer.project_id)

    letting = offer.is_letting
    landlord = project.client_contact
    applicant = offer.contact

    t = Transaction(
        property_id=project.property_id,
        project_id=project.id,
        # 'Leasehold'/'Capital' are the words this field used to take; every
        # other path writes 'Letting'/'Sale', and the list shows what is stored.
        transaction_type='Letting' if letting else 'Sale',
        tenure_type='Leasehold' if letting else None,
        transaction_date=date.today(),
        status='Terms Agreed',
        fee_earner_id=project.fee_earner_id or _fid(None),
        # The two sides, named as this kind of deal names them.
        landlord=(landlord.full_name if letting and landlord is not None else None),
        tenant=(applicant.full_name if letting and applicant is not None else None),
        vendor=(landlord.full_name if not letting and landlord is not None else None),
        purchaser=(applicant.full_name if not letting and applicant is not None else None),
        client=(landlord.full_name if landlord is not None else project.client),
        rent_pa=offer.rent_pa,
        value=(None if letting else offer.amount),
        agreed_value=(offer.rent_pa if letting else offer.amount),
        lease_start=offer.start_date,
        lease_end=offer.lease_end,
        break_clause=offer.break_clause,
        no_break=not bool(offer.break_clause),
        incentive_years=((offer.rent_free_months or 0) / 12.0
                         if offer.rent_free_months else None),
        terms_agreed_date=date.today(),
        notes=offer.conditions,
    )
    db.session.add(t)
    db.session.flush()
    if not t.reference:
        t.reference = next_transaction_reference()
    inherit_party_from_project(t, project)
    offer.transaction_id = t.id
    db.session.commit()
    audit('create', entity='Transaction', entity_id=t.id,
          detail=f'from offer {offer.id}')
    flash('Transaction created from the accepted offer.', 'success')
    return redirect(url_for('transaction_detail', id=t.id))


@app.route('/offers/<int:id>/heads-of-terms')
@requires('edit')
def offer_heads_of_terms(id):
    """The heads of terms for an accepted offer, as a document.

    Every line is read from a record the CRM already holds, so nothing is
    typed twice and the document cannot disagree with the file it came from.
    """
    offer = Offer.query.get_or_404(id)
    if offer.status != 'Accepted':
        flash('Heads of terms are drawn up once the offer is accepted.',
              'warning')
        return _back_to('project_detail', id=offer.project_id)
    try:
        import heads_of_terms
        pdf, name = heads_of_terms.build(offer)
    except Exception as ex:
        app.logger.error('Heads of terms failed for offer %s: %s', offer.id, ex)
        flash(f'The heads of terms could not be produced: {ex}', 'error')
        return _back_to('project_detail', id=offer.project_id)

    audit('download', entity='Offer', entity_id=offer.id, detail='heads of terms')
    from flask import Response
    return Response(pdf, mimetype='application/pdf',
                    headers={'Content-Disposition':
                             f'attachment; filename="{name}"'})


@app.route('/projects/<int:id>/delete', methods=['POST'])
@requires('delete')
def project_delete(id):
    project = Project.query.get_or_404(id)
    for enq in project.enquiries:
        enq.project_id = None
    db.session.delete(project)
    db.session.commit()
    flash('Project deleted.', 'info')
    return redirect(url_for('projects_list'))


@app.route('/projects/<int:id>/documents/add', methods=['POST'])
def document_add(id):
    project = Project.query.get_or_404(id)
    file = request.files.get('file')
    file_data = file_mime = None
    file_size = 0
    doc_name = request.form.get('document_name', '').strip()
    if file and file.filename:
        file_data = file.read()
        file_mime = file.content_type or 'application/octet-stream'
        file_size = len(file_data)
        if not doc_name:
            doc_name = file.filename
    if not doc_name:
        flash('Please provide a document name or upload a file.', 'warning')
        return redirect(url_for('project_detail', id=id) + '#tab-documents')
    doc = ProjectDocument(
        project_id=id,
        folder=request.form['folder'],
        document_name=doc_name,
        notes=request.form.get('notes'),
        file_data=file_data,
        file_mime=file_mime,
        file_size=file_size,
    )
    db.session.add(doc)
    db.session.commit()
    flash('Document added.', 'success')
    return redirect(url_for('project_detail', id=id) + '#tab-documents')


@app.route('/documents/<int:id>/delete', methods=['POST'])
@requires('delete')
def document_delete(id):
    doc = ProjectDocument.query.get_or_404(id)
    project_id = doc.project_id
    db.session.delete(doc)
    db.session.commit()
    flash('Document removed.', 'info')
    return redirect(url_for('project_detail', id=project_id) + '#tab-documents')


@app.route('/documents/<int:id>/download')
def document_download(id):
    from flask import send_file
    import io
    doc = ProjectDocument.query.get_or_404(id)
    if not doc.file_data:
        flash('No file attached to this document.', 'warning')
        return redirect(url_for('project_detail', id=doc.project_id))
    return send_file(
        io.BytesIO(doc.file_data),
        mimetype=doc.file_mime or 'application/octet-stream',
        as_attachment=True,
        download_name=doc.document_name,
    )


# ── Organisations ────────────────────────────────────────────────────────────

def organisation_form_values(org):
    """An organisation's fields as plain form values, shared by both pages.

    Add Organisation and the Organisation Overview render from the same
    components, so they cannot drift apart.
    """
    if org is None:
        return {'status': 'Prospect', 'types': []}

    def d(val):
        return val.isoformat() if val else ''

    values = {name: (getattr(org, name) or '') for name, _key, _c in ORGANISATION_FIELDS}
    values.update({
        'incorporated_on': d(org.incorporated_on),
        'aml_reviewed_on': d(org.aml_reviewed_on),
        'status': org.status or 'Prospect',
        'types': org.type_names,
        'main_contact_id': org.main_contact_id or '',
        'fee_earner_id': org.fee_earner_id or '',
    })
    for name, _key, _c in ORGANISATION_COMPLIANCE_FIELDS:
        values.setdefault(name, getattr(org, name) or '')
    values['marketing_consent'] = bool(org.marketing_consent)
    return values


def _normalise(value):
    """Loose form of a name or number, for comparing two records."""
    return re.sub(r'[^a-z0-9]', '', (value or '').lower())


def _email_domain(email):
    return (email or '').strip().lower().rsplit('@', 1)[-1] if '@' in (email or '') else ''


def possible_duplicates(name, trading_name=None, company_number=None, email=None,
                        phone=None, address=None, ignore_id=None):
    """Organisations that might already be this one.

    Nothing is merged and nothing is refused — this only gathers what looks
    similar so a person can decide. Two companies really can share a trading
    name, and a serviced office really can house dozens of them on one address.
    """
    hits = {}

    def note(org, why):
        if org.id == ignore_id:
            return
        hits.setdefault(org.id, {'org': org, 'why': []})
        if why not in hits[org.id]['why']:
            hits[org.id]['why'].append(why)

    number = _normalise(company_number)
    if number:
        for org in Organisation.query.filter(Organisation.company_number.isnot(None)).all():
            if _normalise(org.company_number) == number:
                note(org, 'the same company registration number')

    for field, label in ((name, 'the same name'), (trading_name, 'the same trading name')):
        key = _normalise(field)
        if not key:
            continue
        for org in Organisation.query.all():
            if key in (_normalise(org.name), _normalise(org.trading_name),
                       _normalise(org.legal_name)):
                note(org, label)

    domain = _email_domain(email)
    # A shared webmail domain says nothing about who anybody is.
    if domain and domain not in {'gmail.com', 'hotmail.com', 'outlook.com',
                                 'yahoo.com', 'icloud.com', 'me.com', 'aol.com'}:
        for org in Organisation.query.filter(Organisation.email.isnot(None)).all():
            if _email_domain(org.email) == domain:
                note(org, 'the same email domain')

    digits = re.sub(r'\D', '', phone or '')
    if len(digits) >= 9:
        for org in Organisation.query.filter(Organisation.phone.isnot(None)).all():
            if re.sub(r'\D', '', org.phone or '')[-9:] == digits[-9:]:
                note(org, 'the same telephone number')

    where = _normalise(address)
    if where and len(where) > 8:
        for org in Organisation.query.all():
            if where in (_normalise(org.address), _normalise(org.registered_address)):
                note(org, 'the same address')

    return sorted(hits.values(), key=lambda h: -len(h['why']))


def _apply_org_types(org, form):
    """Set which types an organisation holds, from the boxes that were ticked."""
    if 'types_submitted' not in form:
        return
    wanted = {t for t in form.getlist('types') if t in ORG_TYPES}
    held = {t.name: t for t in org.types}
    for name in wanted - set(held):
        db.session.add(OrganisationType(organisation_id=org.id, name=name))
    for name, row in held.items():
        if name not in wanted:
            db.session.delete(row)
    # The single old type column is kept in step so nothing that still reads it
    # goes blank, but it is no longer where the answer lives.
    org.org_type = sorted(wanted)[0] if wanted else None


def _organisation_required(form, org=None):
    """What an organisation cannot be saved without. Checked on the server."""
    errors = {}
    if not (form.get('name') or '').strip():
        errors['name'] = 'An organisation needs a name.'
    status = (form.get('status') or '').strip()
    if status and status not in ORG_STATUS_NAMES:
        errors['status'] = f'"{status}" is not an organisation status.'
    elif not status and org is None:
        errors['status'] = 'Choose a status.'
    types = [t for t in form.getlist('types') if t in ORG_TYPES]
    if not types and 'types_submitted' in form:
        errors['types'] = 'Choose at least one type.'
    if not _fid(form.get('fee_earner_id')):
        errors['fee_earner'] = 'Every organisation needs an assigned fee earner.'
    return errors


@app.route('/organisations')
def organisations_list():
    q = (request.args.get('q') or '').strip()
    # The logo is a blob on the row. Without defer() every company's image
    # bytes would be read to draw a list that only needs to know whether
    # there IS one, so the tile asks for it by URL instead and the browser
    # caches it. `logo_mime` stands in for "has a logo" in the template.
    query = Organisation.query.options(db.defer(Organisation.logo_data))
    statuses = [s for s in request.args.getlist('status') if s in ORG_STATUS_NAMES]
    if statuses:
        query = query.filter(Organisation.status.in_(statuses))
    elif request.args.get('archived') != '1':
        # Archived organisations stay on the books; they just keep out of the way.
        query = query.filter(db.or_(Organisation.status.is_(None),
                                    Organisation.status.notin_(ORG_HIDDEN_STATUSES)))
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(
            Organisation.name.ilike(like), Organisation.trading_name.ilike(like),
            Organisation.legal_name.ilike(like), Organisation.company_number.ilike(like),
            Organisation.email.ilike(like), Organisation.org_type.ilike(like),
            Organisation.business_category.ilike(like)))
    orgs = query.order_by(Organisation.name).all()
    return render_template(
        'crm/organisations_list.html', orgs=orgs, q=q, statuses=statuses,
        archived=request.args.get('archived') == '1',
        status_counts={s: Organisation.query.filter(Organisation.status == s).count()
                       for s in ORG_STATUS_NAMES})


@app.route('/organisations/new', methods=['GET', 'POST'])
@requires('create')
def organisation_new():
    if request.method == 'POST':
        form = request.form
        errors = _organisation_required(form)
        near = possible_duplicates(
            form.get('name'), form.get('trading_name'), form.get('company_number'),
            form.get('email'), form.get('phone'), form.get('address'))
        # Warn once. Saying "yes, it really is a different company" gets through.
        if near and form.get('confirm_new') != '1':
            return render_template('crm/organisation_form.html', org=None,
                                   v=dict(form, types=form.getlist('types')),
                                   errors=errors, duplicates=near,
                                   contacts=[], next_url=form.get('next'))
        if errors:
            return render_template('crm/organisation_form.html', org=None,
                                   v=dict(form, types=form.getlist('types')),
                                   errors=errors, duplicates=[], contacts=[],
                                   next_url=form.get('next'))
        org = Organisation(status=(form.get('status') or 'Prospect'))
        apply_form_fields(org, form, ORGANISATION_FIELDS)
        org.postcode = (org.postcode or '').upper() or None
        db.session.add(org)
        db.session.commit()
        _apply_org_types(org, form)
        db.session.commit()
        _log_activity('status_change', organisation=org, new_status=org.status,
                      body=f'Organisation created (status: {org.status})')
        db.session.commit()
        audit('create', entity='Organisation', entity_id=org.id, detail=org.name)
        flash('Organisation added.', 'success')
        if form.get('next'):
            return redirect(form['next'])
        return redirect(url_for('organisation_detail', id=org.id))
    return render_template('crm/organisation_form.html', org=None,
                           v=organisation_form_values(None), errors={},
                           duplicates=[], contacts=[],
                           next_url=request.args.get('next'))


@app.route('/organisations/<int:id>')
def organisation_detail(id):
    org = Organisation.query.get_or_404(id)
    return render_template(
        'crm/organisation_detail.html', org=org, v=organisation_form_values(org),
        errors={}, today=date.today(),
        contacts=Contact.query.order_by(Contact.last_name, Contact.first_name).all(),
        properties=Property.query.order_by(Property.address).all(),
        projects=Project.query.order_by(Project.name).all(),
        transactions=Transaction.query.order_by(Transaction.reference).all(),
        enquiries=Enquiry.query.filter_by(organisation_id=id)
                               .order_by(Enquiry.created_at.desc()).all(),
        activity=ContactActivity.query.filter_by(organisation_id=id)
                                      .order_by(ContactActivity.created_at.desc()).limit(30).all(),
        history=AuditLog.query.filter_by(entity='Organisation', entity_id=str(id))
                              .order_by(AuditLog.at.desc()).limit(20).all(),
        suggestions=organisation_link_suggestions(org),
        can_see_compliance=current_user.can('admin'))


@app.route('/organisations/<int:id>/save', methods=['POST'])
@requires('edit')
def organisation_save(id):
    """Save the overview. Only the fields the page sent are written."""
    org = Organisation.query.get_or_404(id)
    form = request.form
    errors = _organisation_required(form, org)
    if errors:
        for message in errors.values():
            flash(message, 'error')
        return redirect(url_for('organisation_detail', id=id))

    apply_form_fields(org, form, ORGANISATION_FIELDS)
    if 'postcode' in form:
        org.postcode = (org.postcode or '').upper() or None
    if 'main_contact_id' in form:
        chosen = (form.get('main_contact_id') or '').strip()
        org.main_contact_id = int(chosen) if chosen.isdigit() else None

    # Compliance and accounts are only writable by someone allowed to see them.
    if current_user.can('admin'):
        apply_form_fields(org, form, ORGANISATION_COMPLIANCE_FIELDS)
        if 'compliance_submitted' in form:
            org.marketing_consent = form.get('marketing_consent') == '1'
    elif any(k in form for k, _f, _c in ORGANISATION_COMPLIANCE_FIELDS):
        audit('denied', entity='Organisation', entity_id=id,
              detail='tried to write compliance or accounts fields')
        flash('Compliance and accounts details were not saved — '
              'your account cannot change them.', 'error')

    _apply_org_types(org, form)
    _apply_org_status(form.get('status'), org)
    db.session.commit()
    audit('edit', entity='Organisation', entity_id=org.id, detail=org.name)
    flash('Organisation saved.', 'success')
    return redirect(url_for('organisation_detail', id=org.id))


def _apply_org_status(new_status, org):
    """Set an organisation's status and record the change.

    Organisations have their own vocabulary — a company can be a current
    occupier or marked do not contact, neither of which means anything for a
    person — so this checks against that list rather than the contact one.
    A status is only ever changed by somebody choosing it.
    """
    if new_status not in ORG_STATUS_NAMES:
        return False
    old = org.status
    if old == new_status:
        return False
    org.status = new_status
    _log_activity('status_change', organisation=org, old_status=old,
                  new_status=new_status,
                  body=f'Status changed from {old or "—"} to {new_status}')
    audit('edit', entity='Organisation', entity_id=org.id,
          detail=f'status {old} to {new_status}')
    return True


def may_contact(org):
    """Whether an organisation may be included in a bulk or marketing send.

    The one place that decides. There is no bulk-email feature in the CRM yet;
    this exists so that when one is built it has to come through here rather
    than reading a list of addresses straight out of the table.
    """
    if org is None:
        return False
    return not org.do_not_contact and not org.is_archived


def contactable_organisations():
    """Every organisation a bulk send is allowed to reach.

    Do Not Contact and archived records are dropped in the query, so they
    cannot be reached by forgetting to filter further down.
    """
    return (Organisation.query
            .filter(db.or_(Organisation.status.is_(None),
                           Organisation.status.notin_(
                               ORG_HIDDEN_STATUSES | {ORG_NO_CONTACT})))
            .order_by(Organisation.name).all())


def organisation_link_suggestions(org, limit=12):
    """Places this organisation's name appears as text, unlinked.

    Landlord, client, tenant, vendor and purchaser were free text long before
    they were relationships, and that text is left exactly as it is. This only
    points out where the same name appears, so somebody can confirm the link.
    Nothing here changes a record.
    """
    keys = {_normalise(n) for n in (org.name, org.trading_name, org.legal_name) if n}
    keys.discard('')
    if not keys:
        return []
    linked = {(r.role, r.project_id, r.transaction_id, r.property_id) for r in org.roles}
    found = []
    for project in Project.query.all():
        for text_value, role in ((project.client, 'Client'),
                                 (project.landlord_name, 'Landlord')):
            if _normalise(text_value) in keys and \
                    (role, project.id, None, None) not in linked:
                found.append({'role': role, 'kind': 'project', 'record': project,
                              'label': project.name, 'text': text_value,
                              'url': url_for('project_detail', id=project.id),
                              'project_id': project.id})
    for t in Transaction.query.all():
        for text_value, role in ((t.client, 'Client'), (t.landlord, 'Landlord'),
                                 (t.tenant, 'Tenant'), (t.vendor, 'Vendor'),
                                 (t.purchaser, 'Purchaser')):
            if _normalise(text_value) in keys and \
                    (role, None, t.id, None) not in linked:
                found.append({'role': role, 'kind': 'transaction', 'record': t,
                              'label': t.reference or 'Transaction', 'text': text_value,
                              'url': url_for('transaction_detail', id=t.id),
                              'transaction_id': t.id})
    return found[:limit]


def _role_target(form):
    """Which record a relationship is being attached to."""
    out = {}
    for key, field in (('property_id', 'property_id'), ('project_id', 'project_id'),
                       ('transaction_id', 'transaction_id')):
        value = (form.get(field) or '').strip()
        out[key] = int(value) if value.isdigit() else None
    return out


@app.route('/organisations/<int:id>/logo')
def organisation_logo_image(id):
    """Serve a company's logo.

    Entirely separate from listing_photo_image: an organisation id and a
    listing-photo id are different numbering, and serving one from the other
    would put a stranger's building against a company's name.
    """
    from flask import send_file
    import io as _io
    org = Organisation.query.get_or_404(id)
    if not org.logo_data:
        abort(404)
    resp = send_file(_io.BytesIO(org.logo_data),
                     mimetype=org.logo_mime or 'image/png')
    # Not immutable: a logo can be replaced on the same id, unlike a photo.
    # An hour is long enough to keep a list snappy and short enough that a
    # correction shows up the same morning.
    resp.headers['Cache-Control'] = 'private, max-age=3600'
    return resp


def _store_org_logo(org, data, mime, source, origin=None, note=None):
    """Put an image on the record, or record why there is none.

    Re-encoded through Pillow rather than stored as it arrived: it proves the
    bytes really are an image before they are kept, strips any metadata that
    came with them, and holds the size down. A logo is shown at 72px at the
    largest, so 256px square is generous.
    """
    import io as _io
    if data is None:
        org.logo_note = note
        org.logo_tried_on = date.today()
        return False
    try:
        from PIL import Image
        im = Image.open(_io.BytesIO(data))
        im.load()
        if im.mode not in ('RGB', 'RGBA', 'L'):
            im = im.convert('RGBA')
        im.thumbnail((256, 256), Image.LANCZOS)
        buf = _io.BytesIO()
        # PNG throughout, so transparency survives — most logos rely on it.
        im.convert('RGBA').save(buf, format='PNG', optimize=True)
        org.logo_data = buf.getvalue()
        org.logo_mime = 'image/png'
    except Exception:
        app.logger.exception('Could not read a logo for organisation %s', org.id)
        org.logo_note = 'That file could not be read as an image.'
        org.logo_tried_on = date.today()
        return False
    org.logo_source = source
    org.logo_origin = origin
    org.logo_note = None
    org.logo_tried_on = date.today()
    return True


@app.route('/organisations/<int:id>/logo/upload', methods=['POST'])
def organisation_logo_upload(id):
    org = Organisation.query.get_or_404(id)
    f = request.files.get('logo')
    if not f or not f.filename:
        flash('Choose an image file to upload.', 'error')
    elif _store_org_logo(org, f.read(), f.mimetype, 'upload', origin=f.filename):
        db.session.commit()
        flash(f'Logo set for {org.name}.', 'success')
    else:
        db.session.commit()
        flash(org.logo_note or 'That file could not be used.', 'error')
    return redirect(url_for('organisation_detail', id=org.id))


@app.route('/organisations/<int:id>/logo/fetch', methods=['POST'])
def organisation_logo_fetch(id):
    """Look for the logo on the company's own website.

    Asked for by hand, never on a page load: it is an outbound request to a
    third party, it can be slow, and a company that has no usable logo would
    otherwise be retried on every view. The outcome is recorded either way.
    """
    org = Organisation.query.get_or_404(id)
    if not org.website:
        flash('Add the company\u2019s website first, then look again.', 'error')
        return redirect(url_for('organisation_detail', id=org.id))
    import org_logo
    found = org_logo.fetch_logo(org.website)        # a dict; never raises
    if found['ok']:
        _store_org_logo(org, found['data'], found['mime'], 'website',
                        origin=found['url'])
        db.session.commit()
        # The source is named rather than hidden, because a favicon dug out of
        # a site root deserves a glance in a way a declared logo does not.
        flash(f"Logo taken from {found['source']} at {found['url']}.", 'success')
    else:
        _store_org_logo(org, None, None, None, note=found['reason'])
        db.session.commit()
        flash(f"No logo found: {found['reason']}", 'error')
    return redirect(url_for('organisation_detail', id=org.id))


@app.route('/organisations/<int:id>/logo/clear', methods=['POST'])
def organisation_logo_clear(id):
    org = Organisation.query.get_or_404(id)
    org.logo_data = org.logo_mime = org.logo_source = org.logo_origin = None
    org.logo_note = org.logo_tried_on = None
    db.session.commit()
    flash(f'Logo removed from {org.name}. The category icon is shown instead.',
          'success')
    return redirect(url_for('organisation_detail', id=org.id))


@app.route('/organisations/<int:id>/roles', methods=['POST'])
@requires('edit')
def organisation_role_add(id):
    """Link an organisation to a property, project or transaction in a role."""
    org = Organisation.query.get_or_404(id)
    role = (request.form.get('role') or '').strip()
    if role not in ORG_ROLE_NAMES:
        flash(f'"{role}" is not a relationship this CRM records.', 'error')
        return redirect(url_for('organisation_detail', id=id))

    target = _role_target(request.form)
    if not any(target.values()) and role != 'Applicant':
        flash('Choose the property, project or transaction this relationship is about.',
              'error')
        return redirect(url_for('organisation_detail', id=id))

    contact_id = (request.form.get('contact_id') or '').strip()
    link = OrganisationRole(
        organisation_id=org.id, role=role, **target,
        contact_id=int(contact_id) if contact_id.isdigit() else None,
        start_date=_parse_date(request.form.get('start_date')) or date.today(),
        end_date=_parse_date(request.form.get('end_date')),
        notes=_ftext(request.form.get('notes')),
        created_by=getattr(current_user, 'username', None))
    db.session.add(link)
    db.session.commit()
    audit('create', entity='Organisation', entity_id=org.id,
          detail=f'linked as {role}')
    _log_activity('note', organisation=org, body=f'Linked as {role}.')
    db.session.commit()
    flash(f'{org.name} linked as {role.lower()}.', 'success')
    return redirect(url_for('organisation_detail', id=id) + '#relationships')


@app.route('/organisations/<int:id>/roles/<int:rid>/end', methods=['POST'])
@requires('edit')
def organisation_role_end(id, rid):
    """Close a relationship. The row stays: what a company used to be is history."""
    link = OrganisationRole.query.filter_by(id=rid, organisation_id=id).first_or_404()
    link.end_date = _parse_date(request.form.get('end_date')) or date.today()
    link.ended_by = getattr(current_user, 'username', None)
    db.session.commit()
    audit('edit', entity='Organisation', entity_id=id,
          detail=f'ended {link.role} relationship')
    _log_activity('note', organisation=link.organisation,
                  body=f'{link.role} relationship ended.')
    db.session.commit()
    flash('Relationship ended. Its history has been kept.', 'success')
    return redirect(url_for('organisation_detail', id=id) + '#relationships')


@app.route('/organisations/<int:id>/roles/<int:rid>/reopen', methods=['POST'])
@requires('edit')
def organisation_role_reopen(id, rid):
    link = OrganisationRole.query.filter_by(id=rid, organisation_id=id).first_or_404()
    link.end_date = None
    link.ended_by = None
    db.session.commit()
    audit('edit', entity='Organisation', entity_id=id, detail=f'reopened {link.role}')
    flash('Relationship reopened.', 'success')
    return redirect(url_for('organisation_detail', id=id) + '#relationships')


@app.route('/organisations/<int:id>/requirements', methods=['POST'])
@requires('edit')
def organisation_requirement_add(id):
    """What this organisation is looking for. It may be looking for several."""
    org = Organisation.query.get_or_404(id)
    req = OrganisationRequirement(
        organisation_id=org.id,
        title=_ftext(request.form.get('title')) or 'Requirement',
        locations=_ftext(request.form.get('locations')),
        property_type=_ftext(request.form.get('property_type')),
        intended_use=_ftext(request.form.get('intended_use')),
        use_class=_ftext(request.form.get('use_class')),
        size_min=_fnum(request.form.get('size_min')),
        size_max=_fnum(request.form.get('size_max')),
        rent_min=_fnum(request.form.get('rent_min')),
        rent_max=_fnum(request.form.get('rent_max')),
        price_min=_fnum(request.form.get('price_min')),
        price_max=_fnum(request.form.get('price_max')),
        tenure=_ftext(request.form.get('tenure')),
        occupation_from=_parse_date(request.form.get('occupation_from')),
        lease_length=_ftext(request.form.get('lease_length')),
        extra=_ftext(request.form.get('extra')))
    db.session.add(req)
    db.session.commit()
    audit('create', entity='Organisation', entity_id=org.id, detail='requirement added')
    flash('Requirement added.', 'success')
    return redirect(url_for('organisation_detail', id=id) + '#requirements')


@app.route('/organisations/<int:id>/requirements/<int:rid>/close', methods=['POST'])
@requires('edit')
def organisation_requirement_close(id, rid):
    req = OrganisationRequirement.query.filter_by(id=rid, organisation_id=id).first_or_404()
    req.active = not req.active
    db.session.commit()
    audit('edit', entity='Organisation', entity_id=id,
          detail=('reopened' if req.active else 'closed') + ' a requirement')
    return redirect(url_for('organisation_detail', id=id) + '#requirements')


@app.route('/api/contacts')
def api_contacts():
    """People, for a client or tenant selector.

    Searches what somebody would actually type: the person's name, the company
    they belong to, their email or their telephone number. Returns the
    contact's id, so a record links to the person rather than copying a name.
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    like = f'%{q}%'

    # A landlord field looks for landlords. Left blank it searches everybody,
    # which is what a general contact box wants.
    kind = (request.args.get('type') or '').strip()
    if kind not in CONTACT_TYPES:
        kind = None
    found = {c.id: c for c in Contact.query.filter(db.or_(
        Contact.first_name.ilike(like), Contact.last_name.ilike(like),
        Contact.email.ilike(like), Contact.phone.ilike(like),
        Contact.mobile.ilike(like))).limit(25).all()}

    # Somebody looking for "Marsden" usually means the company, not a surname.
    for org in Organisation.query.filter(db.or_(
            Organisation.name.ilike(like), Organisation.trading_name.ilike(like)
            )).limit(10).all():
        for person in org.contacts:
            found.setdefault(person.id, person)

    # A telephone number is typed with spaces as often as not.
    digits = re.sub(r'\D', '', q)
    if len(digits) >= 6:
        for person in Contact.query.filter(db.or_(
                Contact.phone.isnot(None), Contact.mobile.isnot(None))).limit(400).all():
            joined = re.sub(r'\D', '', f'{person.phone or ""}{person.mobile or ""}')
            if digits in joined:
                found.setdefault(person.id, person)

    if kind:
        found = {i: c for i, c in found.items() if (c.contact_type or '') == kind}

    rows = list(found.values())[:25]
    return jsonify([{
        'id': c.id,
        'label': contact_label(c),
        'name': c.full_name,
        'company': c.organisation.name if c.organisation else None,
        'job_title': c.job_title,
        'email': c.email,
        'phone': c.phone or c.mobile,
        'url': url_for('contact_detail', id=c.id),
    } for c in rows])


def organisation_holds(org, role):
    """Whether this organisation is a landlord, a tenant, a seller or a buyer.

    Three ways of saying the same thing have accumulated, and any of them
    counts — being strict about which signal to read would hide organisations
    that plainly hold the role:

      - a role recorded against a property, project or transaction
      - the type ticked on the organisation itself
      - a contact there whose own type says so

    What it is not is generous about the role itself. A tenant search returns
    tenants.
    """
    if not role:
        return True
    if any(r.role == role for r in (org.roles or [])):
        return True
    if role in (org.type_names or []):
        return True
    return any((c.contact_type or '') == role for c in (org.contacts or []))


def contacts_for_role(org, role):
    """The people at this organisation who hold the role, or all of them.

    Falling back to everybody matters: a landlord company whose contacts have
    not been typed yet would otherwise offer nobody to speak to, and the field
    would look broken rather than merely empty.
    """
    people = list(org.contacts or [])
    if not role:
        return people
    return [c for c in people if (c.contact_type or '') == role] or people


app.jinja_env.globals['contacts_for_role'] = contacts_for_role


def party_person(transaction, role):
    """Who to ring for one side of a deal, and how the CRM worked it out.

    Most transactions on the record name their parties as text typed into the
    field, from before an organisation could be linked at all. Those names are
    very often somebody the CRM already holds a record for, so the details are
    there to be shown — they were only ever unreachable because nothing joined
    the two up.

    Returns (contact, how) or (None, None). `how` says where the person came
    from, because a name matched by text is not the same claim as a party
    somebody linked on purpose, and the page should not pretend otherwise.

    Matching is deliberately strict: a whole name, ignoring case and
    surrounding space, and never a partial or fuzzy one. Showing the wrong
    person's mobile number beside a deal is far worse than showing none.
    """
    if transaction is None or not role:
        return None, None

    link = current_org_link(role, transaction_id=transaction.id)
    if link is not None:
        who = link.contact or link.organisation.main_contact
        if who is not None:
            return who, 'linked'

    typed = dict((r, value) for r, value, _ in transaction.party_roles).get(role)
    typed = (typed or '').strip()
    if not typed:
        return None, None
    wanted = typed.lower()

    # An organisation of that name: the person is whoever holds the role there.
    for org in Organisation.query.all():
        names = [org.name, org.trading_name, org.legal_name]
        if any((n or '').strip().lower() == wanted for n in names):
            people = contacts_for_role(org, role)
            who = org.main_contact or (people[0] if len(people) == 1 else None)
            if who is not None:
                return who, 'matched'
            return None, None

    # Failing that, a person of that name. Only where there is exactly one, so
    # two people sharing a name never resolve to a guess.
    people = [c for c in Contact.query.all()
              if (c.full_name or '').strip().lower() == wanted]
    if len(people) == 1:
        return people[0], 'matched'
    return None, None


app.jinja_env.globals['party_person'] = party_person


@app.route('/api/organisations')
def api_organisations():
    """The searchable picker behind every Landlord / Tenant / Client field.

    Searches the things somebody would actually type: the company's names, its
    registration number, a contact's name or email, a property address and a
    project reference. Returns the organisation's id so the record is linked
    rather than its details being copied.
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    like = f'%{q}%'

    # Which side of a deal this field is filling. Without it the Landlord box
    # and the Tenant box searched the same thing — everything — which is why a
    # tenant search brought back clients, and a landlord search brought back
    # whatever happened to match the letters typed.
    role = (request.args.get('role') or '').strip()
    if role not in ORG_ROLE_NAMES:
        role = None
    found = {o.id: o for o in Organisation.query.filter(db.or_(
        Organisation.name.ilike(like), Organisation.trading_name.ilike(like),
        Organisation.legal_name.ilike(like), Organisation.company_number.ilike(like),
        Organisation.email.ilike(like))).limit(25).all()}

    for c in Contact.query.filter(db.and_(
            Contact.organisation_id.isnot(None),
            db.or_(Contact.first_name.ilike(like), Contact.last_name.ilike(like),
                   Contact.email.ilike(like)))).limit(25).all():
        if c.organisation and c.organisation_id not in found:
            found[c.organisation_id] = c.organisation

    for link in OrganisationRole.query.limit(500).all():
        if link.organisation_id in found:
            continue
        target = link.attached_to
        text_value = ''
        if link.property_ref:
            text_value = link.property_ref.address or ''
        elif link.project:
            text_value = f'{link.project.name} {link.project.project_ref or ""}'
        if target and q.lower() in text_value.lower():
            found[link.organisation_id] = link.organisation

    if role:
        found = {i: o for i, o in found.items() if organisation_holds(o, role)}

    return jsonify([{
        'id': o.id, 'name': o.name, 'trading_name': o.trading_name,
        'types': o.type_names, 'status': o.status,
        'do_not_contact': o.do_not_contact,
        'main_contact': o.main_contact.full_name if o.main_contact else None,
        'url': url_for('organisation_detail', id=o.id),
    } for o in list(found.values())[:25]])


def _link_target(data):
    """Which record a link is being made against, from a form or JSON body."""
    out = {}
    for field in ('property_id', 'project_id', 'transaction_id'):
        raw = str(data.get(field) or '').strip()
        out[field] = int(raw) if raw.isdigit() else None
    return out


def current_org_link(role, **target):
    """The organisation currently in this role on this record, if any.

    A record can have held the same role several times over the years; this is
    the one running now, so a field shows who the client *is* rather than who
    it once was.
    """
    query = OrganisationRole.query.filter_by(role=role)
    for field, value in target.items():
        query = query.filter(getattr(OrganisationRole, field) == value)
    live = [r for r in query.order_by(OrganisationRole.start_date.desc()).all()
            if r.is_current]
    return live[0] if live else None


app.jinja_env.globals['current_org_link'] = current_org_link


@app.route('/api/organisations/link', methods=['POST'])
@requires('edit')
def api_organisation_link():
    """Attach an organisation to a project, transaction or property in a role.

    This writes a relationship, not a copy: the record keeps the organisation's
    id, so changing the company's name or contact anywhere changes it here too.
    Whatever was typed as free text before is left exactly as it is.
    """
    data = request.get_json(silent=True) or request.form
    role = (data.get('role') or '').strip()
    if role not in ORG_ROLE_NAMES:
        return jsonify({'ok': False, 'error': f'"{role}" is not a relationship.'}), 400

    target = _link_target(data)
    if not any(target.values()):
        return jsonify({'ok': False, 'error': 'Nothing to link it to.'}), 400

    raw = str(data.get('organisation_id') or '').strip()
    if not raw.isdigit():
        return jsonify({'ok': False, 'error': 'Choose an organisation.'}), 400
    org = Organisation.query.get(int(raw))
    if org is None:
        return jsonify({'ok': False, 'error': 'That organisation no longer exists.'}), 404

    contact_raw = str(data.get('contact_id') or '').strip()
    contact_id = int(contact_raw) if contact_raw.isdigit() else None

    existing = current_org_link(role, **target)
    if existing and existing.organisation_id == org.id:
        existing.contact_id = contact_id          # same company, different person
        db.session.commit()
        audit('edit', entity='Organisation', entity_id=org.id,
              detail=f'{role} contact changed')
        return jsonify({'ok': True, 'link': _link_json(existing)})

    if existing:
        # The role has changed hands. The old one is closed, never deleted.
        existing.end_date = date.today()
        existing.ended_by = getattr(current_user, 'username', None)

    # A buyer is chosen from people already on the CRM, so choosing them
    # brings their details with them: the contact filed as the buyer, or the
    # only person there. Other roles are left as they were.
    if role == 'Buyer' and contact_id is None:
        people = list(org.contacts or [])
        typed = [c for c in people if (c.contact_type or '') == 'Buyer']
        pick = typed[0] if typed else (people[0] if len(people) == 1 else None)
        contact_id = pick.id if pick else None

    link = OrganisationRole(organisation_id=org.id, role=role, contact_id=contact_id,
                            start_date=date.today(),
                            created_by=getattr(current_user, 'username', None),
                            **target)
    db.session.add(link)
    db.session.commit()
    audit('create', entity='Organisation', entity_id=org.id,
          detail=f'linked as {role}')
    _log_activity('note', organisation=org, body=f'Linked as {role}.')
    db.session.commit()
    return jsonify({'ok': True, 'link': _link_json(link)})


@app.route('/api/organisations/unlink', methods=['POST'])
@requires('edit')
def api_organisation_unlink():
    """End the current link in this role. The relationship keeps its history."""
    data = request.get_json(silent=True) or request.form
    role = (data.get('role') or '').strip()
    link = current_org_link(role, **_link_target(data))
    if link is None:
        return jsonify({'ok': True, 'link': None})
    link.end_date = date.today()
    link.ended_by = getattr(current_user, 'username', None)
    db.session.commit()
    audit('edit', entity='Organisation', entity_id=link.organisation_id,
          detail=f'ended {role} link')
    return jsonify({'ok': True, 'link': None})


def _link_json(link):
    org = link.organisation
    return {
        'role': link.role,
        'organisation_id': org.id, 'name': org.name,
        'trading_name': org.trading_name, 'types': org.type_names,
        'status': org.status, 'do_not_contact': org.do_not_contact,
        'contact_id': link.contact_id,
        'contact': link.contact.full_name if link.contact else None,
        'main_contact': org.main_contact.full_name if org.main_contact else None,
        'url': url_for('organisation_detail', id=org.id),
    }


@app.route('/api/organisations/<int:id>/contacts')
def api_organisation_contacts(id):
    """Who works at this organisation, for the relationship-contact box.

    Narrowed to the role the field is filling where one is given, so the
    person offered as the tenant contact is a tenant. Everybody is offered
    when none of them is typed, rather than nobody.
    """
    org = Organisation.query.get_or_404(id)
    role = (request.args.get('role') or '').strip() or None
    return jsonify([{'id': c.id, 'name': c.full_name,
                     'job_title': c.job_title,
                     'contact_type': c.contact_type,
                     'email': c.email,
                     'phone': c.mobile or c.phone,
                     'is_main': c.id == org.main_contact_id}
                    for c in contacts_for_role(org, role)])


@app.route('/api/organisations/quick', methods=['POST'])
@requires('create')
def api_organisation_quick():
    """Add an organisation without leaving the page you were filling in.

    Duplicates are checked first and reported back rather than created; the
    caller decides whether to open the existing one or insist. Nothing already
    typed on the page behind this is touched.
    """
    data = request.get_json(silent=True) or request.form
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': 'An organisation needs a name.'}), 400
    earner_id = _fid(data.get('fee_earner_id') or data.get('fee_earner'))
    if not earner_id:
        return jsonify({'ok': False, 'error': 'Choose an assigned fee earner.'}), 400
    status = (data.get('status') or 'Prospect').strip()
    if status not in ORG_STATUS_NAMES:
        return jsonify({'ok': False, 'error': f'"{status}" is not a status.'}), 400
    types = [t for t in (data.get('types') or []) if t in ORG_TYPES] \
        if isinstance(data.get('types'), list) else \
        [t for t in request.form.getlist('types') if t in ORG_TYPES]

    if data.get('confirm_new') != True and str(data.get('confirm_new')) != '1':
        near = possible_duplicates(name, data.get('trading_name'),
                                   data.get('company_number'), data.get('email'),
                                   data.get('phone'))
        if near:
            return jsonify({'ok': False, 'duplicates': [{
                'id': h['org'].id, 'name': h['org'].name,
                'why': h['why'], 'status': h['org'].status,
                'types': h['org'].type_names,
                'url': url_for('organisation_detail', id=h['org'].id),
            } for h in near]}), 409

    org = Organisation(name=name, status=status, fee_earner_id=earner_id,
                       trading_name=_ftext(data.get('trading_name')),
                       company_number=_ftext(data.get('company_number')),
                       email=_ftext(data.get('email')),
                       phone=_ftext(data.get('phone')))
    db.session.add(org)
    db.session.commit()
    for name_of_type in types:
        db.session.add(OrganisationType(organisation_id=org.id, name=name_of_type))
    org.org_type = sorted(types)[0] if types else None
    db.session.commit()
    _log_activity('status_change', organisation=org, new_status=org.status,
                  body=f'Organisation created (status: {org.status})')
    db.session.commit()
    audit('create', entity='Organisation', entity_id=org.id,
          detail=f'{org.name} (added from a linked record)')
    return jsonify({'ok': True, 'organisation': {
        'id': org.id, 'name': org.name, 'trading_name': org.trading_name,
        'types': org.type_names, 'status': org.status,
        'do_not_contact': org.do_not_contact, 'main_contact': None,
        'url': url_for('organisation_detail', id=org.id)}})


@app.route('/organisations/<int:id>/edit', methods=['GET', 'POST'])
def organisation_edit(id):
    """Kept so older links still work. Editing happens on the record itself."""
    return redirect(url_for('organisation_detail', id=id))


# ── Deleting records ─────────────────────────────────────────────────────────

def delete_record(obj, label, redirect_endpoint, **kw):
    """Delete a record, rolling back and explaining if the database refuses.

    The cascades on the models decide what goes with a record. This wrapper is
    the backstop: if some future relationship is left without one, the person
    gets a clear message and an intact database instead of a 500 page.
    """
    from sqlalchemy.exc import SQLAlchemyError
    try:
        entity_id = getattr(obj, 'id', None)
        db.session.delete(obj)
        db.session.commit()
        audit('delete', entity=label, entity_id=entity_id)
        flash(f'{label} deleted.', 'info')
    except SQLAlchemyError as ex:
        db.session.rollback()
        app.logger.exception('Delete failed for %s', label)
        flash(f'{label} could not be deleted — it is still linked to other records. '
              f'({type(ex).__name__})', 'danger')
    return redirect(url_for(redirect_endpoint, **kw))


@app.route('/organisations/<int:id>/delete', methods=['POST'])
@requires('delete')
def organisation_delete(id):
    org = Organisation.query.get_or_404(id)
    return delete_record(org, 'Organisation', 'organisations_list')


# ── Contacts ─────────────────────────────────────────────────────────────────

# One sidebar page per type. Each also gathers the older labels that meant the
# same thing, so nobody filed years ago as a "Client" or a "Prospective
# Tenant" disappears from the list they have always been in.
CONTACT_SECTIONS = {
    'Landlord': ['Landlord', 'Client', 'Prospective Landlord'],
    'Tenant':   ['Tenant', 'Prospective Tenant'],
    'Buyer':    ['Buyer', 'Prospective Buyer', 'Investor'],
    'Seller':   ['Seller', 'Vendor'],
}


@app.route('/contacts')
def contacts_list():
    q = request.args.get('q', '')
    ctype = request.args.get('type', '')   # which sidebar page this is
    query = Contact.query
    # Each sidebar page is one of these. A landlord is the client on a letting
    # instruction, so Clients covers both; Tenants covers prospective ones too.
    _type_groups = CONTACT_SECTIONS
    if ctype in _type_groups:
        query = query.filter(Contact.contact_type.in_(_type_groups[ctype]))

    # Filter by the roles somebody actually holds. A role is a record, so this
    # asks the roles table rather than reading a label off the contact.
    roles_wanted = [r for r in request.args.getlist('role')
                    if r in CONTACT_ROLE_NAMES]
    if roles_wanted:
        held = (db.session.query(ContactRole.contact_id)
                .filter(ContactRole.role.in_(roles_wanted))
                .filter(db.or_(ContactRole.end_date.is_(None),
                               ContactRole.end_date > date.today()))
                .subquery())
        query = query.filter(Contact.id.in_(db.select(held.c.contact_id)))
    # Filter by tag. Matched on the stored text rather than a join, because a
    # tag list is short and this keeps the tag itself free-form.
    tags_wanted = [t for t in request.args.getlist('tag') if t.strip()]
    for tag in tags_wanted:
        query = query.filter(Contact.tags.ilike(f'%{tag}%'))

    # Multi-select status filter. With none chosen, hide Archived from the default view.
    statuses = [s for s in request.args.getlist('status') if s in CONTACT_STATUSES]
    if statuses:
        query = query.filter(Contact.status.in_(statuses))
    else:
        query = query.filter(db.or_(Contact.status.is_(None),
                                    Contact.status.notin_(ARCHIVED_STATUSES)))
    if q:
        query = query.filter(
            db.or_(Contact.first_name.ilike(f'%{q}%'), Contact.last_name.ilike(f'%{q}%'),
                   Contact.email.ilike(f'%{q}%'), Contact.contact_type.ilike(f'%{q}%'),
                   Contact.tags.ilike(f'%{q}%'))
        )
    sort = request.args.get('sort', 'name')
    orders = {
        'name': (Contact.last_name, Contact.first_name),
        'added': (Contact.created_at.desc(),),
        'company': (Contact.organisation_id, Contact.last_name),
    }
    contacts = query.order_by(*orders.get(sort, orders['name'])).all()
    # Counts for the section tabs
    counts = {k: Contact.query.filter(Contact.contact_type.in_(v)).count()
              for k, v in _type_groups.items()}
    # How many people hold each role, for the filter chips.
    role_counts = dict(
        db.session.query(ContactRole.role, db.func.count(db.distinct(ContactRole.contact_id)))
        .filter(db.or_(ContactRole.end_date.is_(None),
                       ContactRole.end_date > date.today()))
        .group_by(ContactRole.role).all())
    counts['all'] = Contact.query.count()
    status_counts = {s: Contact.query.filter(Contact.status == s).count()
                     for s in CONTACT_STATUSES}
    # `ilike` matches a substring, so "Key" would also bring back "Key account".
    # Narrow it to whole tags now the rows are in hand.
    if tags_wanted:
        wanted = {t.lower() for t in tags_wanted}
        contacts = [c for c in contacts
                    if wanted <= {t.lower() for t in contact_tags(c)}]
    return render_template('crm/contacts_list.html', contacts=contacts, q=q,
                           ctype=ctype, counts=counts, statuses=statuses,
                           status_counts=status_counts, roles_wanted=roles_wanted,
                           role_counts=role_counts, sort=sort,
                           tags_wanted=tags_wanted, tag_counts=all_tags())


@app.route('/contacts/new', methods=['GET', 'POST'])
def contact_new():
    organisations = Organisation.query.order_by(Organisation.name).all()
    if request.method == 'POST':
        org_id_raw = request.form.get('organisation_id')
        c = Contact(
            first_name=request.form['first_name'],
            last_name=request.form['last_name'],
            organisation_id=int(org_id_raw) if org_id_raw else None,
            phone=request.form.get('phone'),
            mobile=request.form.get('mobile'),
            email=request.form.get('email'),
            contact_type=(request.form.get('contact_type')
                          if request.form.get('contact_type') in CONTACT_TYPES else None),
            # Added here rather than left out: a contact belongs to whoever is
            # acting, like everything else on the CRM. With one fee earner
            # this settles itself.
            fee_earner_id=_fid(request.form.get('fee_earner_id')),
            notes=request.form.get('notes'),
            req_category=request.form.get('req_category') or None,
            req_property_type=request.form.get('req_property_type') or None,
            req_use_class=request.form.get('req_use_class') or None,
            req_area=request.form.get('req_area') or None,
            req_size_min=float(request.form.get('req_size_min')) if request.form.get('req_size_min','').strip() else None,
            req_size_max=float(request.form.get('req_size_max')) if request.form.get('req_size_max','').strip() else None,
            req_budget_min=float(request.form.get('req_budget_min')) if request.form.get('req_budget_min','').strip() else None,
            req_budget_max=float(request.form.get('req_budget_max')) if request.form.get('req_budget_max','').strip() else None,
            req_budget_unit=request.form.get('req_budget_unit') or 'pa',
            req_notes=request.form.get('req_notes') or None,
            # The add form no longer asks for a status — nobody registers a new
            # contact as Archived. Everyone starts as a Prospect, and the
            # field is edited on the record once it means something.
            status=(request.form.get('status')
                    if request.form.get('status') in CONTACT_STATUSES else 'Prospect'),
            preferred_move_in=_parse_date(request.form.get('preferred_move_in')),
            lease_length=request.form.get('lease_length') or None,
            assigned_agent=request.form.get('assigned_agent') or None,
            last_contact_date=_parse_date(request.form.get('last_contact_date')),
            next_follow_up=_parse_date(request.form.get('next_follow_up')),
        )
        db.session.add(c)
        db.session.commit()
        # The type names a role, and the form may name a further one. Both go
        # on now, so a new contact is never a headline with nothing underneath
        # it. Worked out as a set first: naming Tenant as both the type and the
        # role is one role, not two.
        wanted = {c.contact_type, request.form.get('role')}
        for name in sorted(n for n in wanted if n in CONTACT_ROLE_NAMES):
            db.session.add(ContactRole(contact_id=c.id, role=name))
        db.session.commit()
        _log_activity('status_change', contact=c, new_status=c.status,
                      body=f'Contact created (status: {c.status})')
        db.session.commit()
        flash('Contact added.', 'success')
        return redirect(url_for('contact_detail', id=c.id))
    return render_template('crm/contact_form.html', contact=None, organisations=organisations)


# What a contact is to the agency, as one word: the four sides of the two
# deals this office does. It is the headline; the roles on the record are the
# full picture, because somebody can be a Landlord on one building and a Buyer
# on another at the same time.
#
# The two are kept in step rather than left to disagree. Setting the type
# records the matching role if it is not already there, so a contact typed
# Landlord is never a contact with no Landlord role. Nothing is ever removed:
# changing the type from Buyer to Seller adds Seller and leaves the Buyer role
# alone, because that history is real.
# A solicitor is filed like any other contact, but is never a party to the
# deal, so it is its own type rather than one of the four sides.
CONTACT_TYPES = ['Landlord', 'Tenant', 'Buyer', 'Seller', 'Solicitor']


# Classifications the CRM has stopped using. One still on a record is not
# offered again: it says nothing about what somebody is to a deal, which is
# what the type is for. A prospective applicant is an enquiry, not a kind of
# contact.
RETIRED_CONTACT_TYPES = {'Prospect'}


def contact_type_options(current=None):
    """The types on offer, plus whatever this record already holds.

    A contact filed under an old label keeps it and is offered it, so opening
    and saving cannot silently reclassify somebody -- except where the label
    has been retired, which is not offered at all. The record then shows
    "Not set" and somebody chooses what they actually are.
    """
    options = list(CONTACT_TYPES)
    if current and current not in options \
            and current not in RETIRED_CONTACT_TYPES:
        options.append(current)
    return options


# ── What somebody is looking for ────────────────────────────────────────────
# A requirement belongs to a tenant or a buyer: it is the brief they have given
# us. Its status is the requirement's, not the person's — somebody can stop
# looking without ceasing to be a tenant.

REQUIREMENT_STATUSES = ['Active Requirement', 'On Hold', 'Requirement Satisfied',
                        'Withdrawn']

# Which types are looking for something, and what they are looking at.
LOOKING_FOR = {'Tenant': INSTRUCTION_TO_LET, 'Buyer': INSTRUCTION_FOR_SALE}


def requirement_label(contact):
    """What the requirement box is called for this contact."""
    kind = (contact.contact_type or '').strip()
    return f'{kind} Requirements' if kind in LOOKING_FOR else None


def has_requirement(contact):
    """Whether anything has actually been recorded about what they want."""
    return any([contact.req_area, contact.req_property_type, contact.req_use_class,
                contact.req_size_min, contact.req_size_max, contact.req_budget_min,
                contact.req_budget_max, contact.req_notes, contact.req_use,
                contact.preferred_move_in])


def requirement_is_live(contact):
    """A requirement that should still be bringing properties back.

    Blank counts as live: a requirement typed in before this field existed is
    still a requirement, and quietly dropping it would lose somebody's brief.
    """
    return (contact.req_status or 'Active Requirement') in ('Active Requirement', 'On Hold')


def _listing_property(listing):
    """The property a listing sits on. Listing holds the id, not a relationship."""
    if listing.property_id:
        return Property.query.get(listing.property_id)
    if listing.project is not None:
        return listing.project.property
    return None


def _area_matches(wanted, listing):
    """Whether a listing is in one of the areas asked for.

    Areas are typed as free text — "Fulham, SW6, Chelsea" — because that is how
    people describe where they want to be. Each is matched against the address
    and the postcode, so both a district and a postcode prefix work.
    """
    if not wanted:
        return True
    prop = _listing_property(listing)
    haystack = ' '.join(filter(None, [
        getattr(prop, 'address', None) if prop is not None else None,
        getattr(prop, 'postcode', None) if prop is not None else None,
        listing.unit_name,
    ])).lower()
    for area in (a.strip().lower() for a in wanted.split(',')):
        if area and area in haystack:
            return True
    return False


def _rent_pa(listing):
    """A listing's asking figure as a yearly rent, so budgets compare."""
    if not listing.listing_price:
        return None
    unit = (listing.listing_price_unit or 'pa').lower()
    if unit == 'pcm':
        return listing.listing_price * 12
    if unit == 'poa':
        return None
    return listing.listing_price


def matched_properties(contact, limit=12):
    """Available properties that fit what this contact is looking for.

    Only for the types that are actually looking — a landlord is not shown
    properties to rent. Only available ones, which now means the deal says so
    rather than a label. A requirement that has been satisfied or withdrawn
    matches nothing.

    Every criterion is skipped when it has not been given: somebody who has
    only said "Fulham, under £60,000" should see everything in Fulham under
    £60,000, not nothing because they did not state a size. Each match says
    which criteria it met, so it is clear why it is on the list.
    """
    kind = (contact.contact_type or '').strip()
    instruction = LOOKING_FOR.get(kind)
    if not instruction or not has_requirement(contact) or not requirement_is_live(contact):
        return []

    budget = contact.req_budget_max
    # A sale budget is a capital figure; a letting budget is per year unless
    # it was entered per month.
    if budget and kind == 'Tenant' and (contact.req_budget_unit or 'pa').lower() == 'pcm':
        budget = budget * 12

    out = []
    for listing in _available_listings(instruction):
        prop = _listing_property(listing)
        why = []

        if contact.req_area:
            if not _area_matches(contact.req_area, listing):
                continue
            why.append('area')

        size = listing.size or (prop.size if prop is not None else None)
        if contact.req_size_min or contact.req_size_max:
            if size is None:
                continue                      # cannot say it fits, so it does not
            if contact.req_size_min and size < contact.req_size_min:
                continue
            if contact.req_size_max and size > contact.req_size_max:
                continue
            why.append('size')

        asking = _rent_pa(listing) if kind == 'Tenant' else listing.listing_price
        if budget:
            if asking is None:
                continue                      # price on application cannot be judged
            if asking > budget:
                continue
            why.append('budget')

        if contact.req_property_type and prop is not None:
            if not same_property_type(contact.req_property_type, prop.property_type):
                continue
            why.append('type')

        if contact.req_use_class and prop is not None:
            wanted = (contact.req_use_class or '').strip().lower()
            actual = (getattr(prop, 'website_category', '') or '').strip().lower()
            if wanted and actual and wanted != actual:
                continue
            why.append('use')

        out.append({'listing': listing, 'property': prop, 'why': why,
                    'size': size, 'asking': asking})

    # The closest fit first: the most criteria met, then the cheapest, so the
    # top of the list is the one worth ringing about.
    out.sort(key=lambda m: (-len(m['why']), m['asking'] if m['asking'] else float('inf')))
    return out[:limit]


app.jinja_env.globals['REQUIREMENT_STATUSES'] = REQUIREMENT_STATUSES
app.jinja_env.globals['requirement_label'] = requirement_label
app.jinja_env.globals['has_requirement'] = has_requirement
app.jinja_env.globals['LOOKING_FOR'] = LOOKING_FOR


def sync_type_to_role(contact):
    """Give a contact the role their type names, if they have not got it.

    Additive only. This is what stops the record saying Landlord at the top
    while holding no Landlord role underneath.
    """
    kind = (contact.contact_type or '').strip()
    if kind not in CONTACT_ROLE_NAMES or not contact.id:
        return None
    if any(r.role == kind and r.is_current for r in (contact.roles or [])):
        return None
    role = ContactRole(contact_id=contact.id, role=kind,
                       notes='From the contact type on record')
    db.session.add(role)
    return role


app.jinja_env.globals['CONTACT_TYPES'] = CONTACT_TYPES
app.jinja_env.globals['contact_type_options'] = contact_type_options


def contact_roles(contact, current_only=True):
    """The roles a contact holds, current ones first."""
    if not contact:
        return []
    rows = list(contact.roles or [])
    if current_only:
        rows = [r for r in rows if r.is_current]
    return sorted(rows, key=lambda r: (not r.is_current,
                                       CONTACT_ROLE_NAMES.index(r.role)
                                       if r.role in CONTACT_ROLE_NAMES else 99))


def role_names(contact):
    """Just the names of the roles somebody currently holds, in order."""
    seen, out = set(), []
    for r in contact_roles(contact):
        if r.role not in seen:
            seen.add(r.role)
            out.append(r.role)
    return out


# ── Tags ────────────────────────────────────────────────────────────────────
# A tag is a label the agency puts on somebody: "Key account", "Kings Road",
# "Christmas card". It is deliberately free text, because the useful ones are
# never the ones anybody thought to define in advance. Roles are the opposite
# — a fixed list, because they mean something to the rest of the CRM.

TAG_MAX = 40


def contact_tags(contact):
    """The tags on a contact, in the order they were put there."""
    seen, out = set(), []
    for raw in (contact.tags or '').split(','):
        tag = ' '.join(raw.split())
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            out.append(tag)
    return out


def set_contact_tags(contact, tags):
    """Store tags, de-duplicated case-insensitively and length-capped."""
    seen, out = set(), []
    for raw in tags:
        tag = ' '.join(str(raw).split())[:TAG_MAX]
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            out.append(tag)
    contact.tags = ', '.join(out) or None
    return out


def parse_tags(text):
    """Tags as typed into a box: comma separated, spacing forgiven."""
    return [t for t in (' '.join(p.split()) for p in (text or '').split(',')) if t]


def all_tags():
    """Every tag in use, with how many contacts carry it. Sorted by name so
    the filter list does not reorder itself as people are tagged."""
    counts = {}
    for (raw,) in db.session.query(Contact.tags).filter(Contact.tags.isnot(None)):
        for tag in (' '.join(p.split()) for p in (raw or '').split(',')):
            if tag:
                key = tag.lower()
                name, n = counts.get(key, (tag, 0))
                counts[key] = (name, n + 1)
    return sorted(counts.values(), key=lambda x: x[0].lower())


app.jinja_env.globals['CONTACT_ROLES'] = CONTACT_ROLES
app.jinja_env.globals['CONTACT_ROLE_NAMES'] = CONTACT_ROLE_NAMES
app.jinja_env.globals['contact_roles'] = contact_roles
app.jinja_env.globals['contact_tags'] = contact_tags
app.jinja_env.globals['all_tags'] = all_tags
app.jinja_env.globals['role_names'] = role_names


def linked_properties(contact):
    """Properties this contact genuinely has a relationship with.

    Read from the relationships the CRM already holds, so nothing is linked
    twice and nothing has to be re-entered:

      - the property records where they are the client, and
      - the properties behind the instructions where they are the client.

    This is NOT property matching. Nothing is suggested, scored or inferred
    from what somebody might be looking for — an applicant's requirements are
    a separate thing entirely and belong to the applicant, not to the contact.
    Only a recorded relationship puts a property in this list.
    """
    if not contact:
        return []

    found = {}

    def remember(prop, how, project=None):
        if not prop:
            return
        entry = found.setdefault(prop.id, {
            'property': prop, 'roles': [], 'projects': [],
        })
        if how not in entry['roles']:
            entry['roles'].append(how)
        if project is not None and project not in entry['projects']:
            entry['projects'].append(project)

    # Client on the property record itself.
    for prop in Property.query.filter_by(client_contact_id=contact.id).all():
        remember(prop, 'Client')

    # Client on an instruction, which carries its own property.
    for project in Project.query.filter_by(client_contact_id=contact.id).all():
        if project.property:
            remember(project.property, 'Client', project)

    rows = sorted(found.values(),
                  key=lambda r: (r['property'].address or '').lower())
    for row in rows:
        live = [p for p in row['projects'] if p.instruction_type]
        row['instruction'] = live[0].instruction_type if live else None
        row['project'] = live[0] if live else (row['projects'][0] if row['projects'] else None)
        row['status'] = (row['project'].status if row['project'] else None)
    return rows


app.jinja_env.globals['linked_properties'] = linked_properties


# ── Roles on a contact ──────────────────────────────────────────────────────
# Assigned, changed and ended on the contact record. A role is never a reason
# to make a second contact: the same person picks up another role instead.

def _role_from_form(form, role=None):
    """Read a role form, keeping only what that role actually uses."""
    name = (form.get('role') or '').strip()
    if name not in CONTACT_ROLE_NAMES:
        return None, 'Choose a role.'

    role = role or ContactRole()
    role.role = name
    role.notes = (form.get('notes') or '').strip() or None
    role.property_id = _fint(form.get('property_id'))
    role.project_id = _fint(form.get('project_id'))

    # Dates belong to a tenancy or an instruction; a search has none.
    if name in ROLE_WANTS_DATES:
        role.start_date = _parse_date(form.get('start_date'))
        role.end_date = _parse_date(form.get('end_date'))
    else:
        role.start_date = role.end_date = None

    # A budget and an area belong to somebody looking, not to a sitting tenant.
    if name in ROLE_WANTS_SEARCH:
        role.budget_min = _fnum(form.get('budget_min'))
        role.budget_max = _fnum(form.get('budget_max'))
        role.budget_unit = (form.get('budget_unit') or 'pa').strip() or 'pa'
        role.target_area = (form.get('target_area') or '').strip() or None
        role.size_min = _fnum(form.get('size_min'))
        role.size_max = _fnum(form.get('size_max'))
    else:
        role.budget_min = role.budget_max = None
        role.budget_unit = None
        role.target_area = None
        role.size_min = role.size_max = None

    if role.start_date and role.end_date and role.end_date < role.start_date:
        return None, 'The end date is before the start date.'
    return role, None


@app.route('/contacts/<int:id>/roles/add', methods=['POST'])
@requires('edit')
def contact_role_add(id):
    contact = Contact.query.get_or_404(id)
    role, problem = _role_from_form(request.form)
    if problem:
        flash(problem, 'error')
        return _back_to('contact_detail', id=id)

    # The same role twice, still running, is a duplicate rather than a second
    # relationship — unless it is about a different property.
    same = [r for r in (contact.roles or [])
            if r.role == role.role and r.is_current
            and r.property_id == role.property_id]
    if same:
        flash(f'{contact.first_name} is already recorded as a {role.role}.',
              'warning')
        return _back_to('contact_detail', id=id)

    role.contact_id = contact.id
    db.session.add(role)
    db.session.commit()
    audit('role-added', entity='Contact', entity_id=contact.id,
          detail=f'{role.role}')
    flash(f'{contact.first_name} is now recorded as a {role.role}.', 'success')
    return _back_to('contact_detail', id=id)


@app.route('/contacts/<int:id>/roles/<int:role_id>/edit', methods=['POST'])
@requires('edit')
def contact_role_edit(id, role_id):
    contact = Contact.query.get_or_404(id)
    role = ContactRole.query.filter_by(id=role_id, contact_id=contact.id).first_or_404()
    was = role.role
    updated, problem = _role_from_form(request.form, role)
    if problem:
        flash(problem, 'error')
        return _back_to('contact_detail', id=id)
    db.session.commit()
    audit('role-edited', entity='Contact', entity_id=contact.id,
          detail=f'{was} to {role.role}' if was != role.role else was)
    flash('Role updated.', 'success')
    return _back_to('contact_detail', id=id)


@app.route('/contacts/<int:id>/roles/<int:role_id>/end', methods=['POST'])
@requires('edit')
def contact_role_end(id, role_id):
    """Finish a role without losing it. What somebody used to be is history,
    not a mistake, so the row stays and simply stops being current."""
    contact = Contact.query.get_or_404(id)
    role = ContactRole.query.filter_by(id=role_id, contact_id=contact.id).first_or_404()
    role.end_date = _parse_date(request.form.get('end_date')) or date.today()
    db.session.commit()
    audit('role-ended', entity='Contact', entity_id=contact.id,
          detail=f'{role.role} ended {role.end_date:%d %b %Y}')
    flash(f'{role.role} ended. It is still on the record.', 'success')
    return _back_to('contact_detail', id=id)


@app.route('/contacts/<int:id>/roles/<int:role_id>/delete', methods=['POST'])
@requires('delete')
def contact_role_delete(id, role_id):
    """For a role added in error. Ending one is almost always what is wanted."""
    contact = Contact.query.get_or_404(id)
    role = ContactRole.query.filter_by(id=role_id, contact_id=contact.id).first_or_404()
    name = role.role
    db.session.delete(role)
    db.session.commit()
    audit('role-removed', entity='Contact', entity_id=contact.id, detail=name)
    flash(f'{name} removed.', 'success')
    return _back_to('contact_detail', id=id)


@app.route('/contacts/bulk', methods=['POST'])
@requires('edit')
def contacts_bulk():
    """Do one thing to several contacts at once.

    Selecting forty people and tagging them one at a time is the sort of job
    that quietly does not get done, so the three that come up — tag them,
    record them all as the same role, take them out as a spreadsheet — are
    here. Nothing destructive: none of these removes anything.

    All three are behind the edit permission, export included: taking the
    contact book out as a spreadsheet is the one action here that sends data
    somewhere the CRM cannot see again, so it is not given to a viewer.
    """
    action = request.form.get('action', '')
    ids = []
    for raw in request.form.getlist('ids'):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not ids:
        flash('Nothing was selected.', 'warning')
        return _back_to('contacts_list')

    contacts = Contact.query.filter(Contact.id.in_(ids)).all()
    if not contacts:
        flash('Nothing was selected.', 'warning')
        return _back_to('contacts_list')

    if action == 'tag':
        adding = parse_tags(request.form.get('tag'))
        if not adding:
            flash('Type a tag to add.', 'error')
            return _back_to('contacts_list')
        for c in contacts:
            set_contact_tags(c, contact_tags(c) + adding)
        db.session.commit()
        audit('contacts-tagged', entity='Contact',
              detail=f"{', '.join(adding)} on {len(contacts)} contact(s)")
        flash(f"Tagged {len(contacts)} contact(s) {', '.join(adding)}.", 'success')
        return _back_to('contacts_list')

    if action == 'role':
        role = request.form.get('role', '')
        if role not in CONTACT_ROLE_NAMES:
            flash('Choose a role to assign.', 'error')
            return _back_to('contacts_list')
        added = 0
        for c in contacts:
            # Somebody already recorded as this is left alone rather than
            # given the role twice.
            if any(r.role == role and r.is_current and r.property_id is None
                   for r in (c.roles or [])):
                continue
            db.session.add(ContactRole(contact_id=c.id, role=role,
                                       notes='Assigned in bulk'))
            added += 1
        db.session.commit()
        audit('roles-assigned', entity='Contact',
              detail=f'{role} to {added} contact(s)')
        already = len(contacts) - added
        msg = f'{added} contact(s) recorded as {role}.'
        if already:
            msg += f' {already} already were.'
        flash(msg, 'success')
        return _back_to('contacts_list')

    if action == 'export':
        import csv
        import io as _io
        buf = _io.StringIO()
        w = csv.writer(buf)
        w.writerow(['First name', 'Last name', 'Organisation',
                    'Email', 'Phone', 'Mobile', 'Type', 'Status', 'Roles', 'Tags'])
        order = {cid: n for n, cid in enumerate(ids)}
        for c in sorted(contacts, key=lambda c: order.get(c.id, 0)):
            w.writerow([c.first_name, c.last_name,
                        c.organisation.name if c.organisation else '',
                        c.email or '', c.phone or '', c.mobile or '',
                        c.contact_type or '', c.status or '',
                        '; '.join(role_names(c)), '; '.join(contact_tags(c))])
        audit('contacts-exported', entity='Contact',
              detail=f'{len(contacts)} contact(s)')
        from flask import Response
        stamp = date.today().isoformat()
        return Response(
            buf.getvalue(), mimetype='text/csv',
            headers={'Content-Disposition':
                     f'attachment; filename="contacts-{stamp}.csv"'})

    flash('Choose what to do with the selected contacts.', 'error')
    return _back_to('contacts_list')


@app.route('/contacts/<int:id>')
def contact_detail(id):
    contact = Contact.query.get_or_404(id)
    # No property matching here. A contact is a person, not a requirement:
    # matching belongs to an applicant, where the budget, size, area and
    # tenure are actually known.
    return render_template('crm/contact_detail.html',
                           all_organisations=Organisation.query.order_by(Organisation.name).all(),
                           matches=matched_properties(contact),
                           linked=linked_properties(contact),
                           roles=contact_roles(contact, current_only=False),
                           all_properties=Property.query.order_by(Property.address).all(),
                           all_projects=Project.query.order_by(Project.name).all(),
                           contact=contact)


@app.route('/contacts/<int:id>/edit', methods=['GET', 'POST'])
def contact_edit(id):
    contact = Contact.query.get_or_404(id)
    organisations = Organisation.query.order_by(Organisation.name).all()
    if request.method == 'POST':
        _save_contact_from_form(contact, request.form)
        db.session.commit()
        flash('Contact updated.', 'success')
        return _back_to('contact_detail', id=contact.id)
    return render_template('crm/contact_form.html', contact=contact, organisations=organisations)


# ── Inline editing ───────────────────────────────────────────────────────────

def _fnum(v):
    v = (v or '').replace(',', '').strip()
    try:
        return float(v) if v else None
    except ValueError:
        return None


def _fint(v):
    v = (v or '').strip()
    try:
        return int(float(v)) if v else None
    except ValueError:
        return None


def _fcontact(v):
    """A contact's id, or nothing. Anything that is not a real person is
    refused rather than stored."""
    raw = str(v or '').strip()
    if not raw.isdigit():
        return None
    return int(raw) if Contact.query.get(int(raw)) else None


def _fid(v):
    """A fee earner's id.

    Anything that is not an active account allowed to carry a fee is refused
    rather than stored, so a name cannot be invented by editing the request.

    With one fee earner in the office, anything else — a blank, a name that
    matches no account, an id edited into the request — comes back as that one
    person rather than as nothing. Every record then carries a fee earner
    however it was made: by hand, from the website, from a portal lead. It
    stops being automatic the moment a second account exists, because then
    there is a real choice and the CRM must not make it for anybody.
    """
    raw = str(v or '').strip()
    chosen = int(raw) if raw.isdigit() else None
    if chosen is not None and any(p.id == chosen for p in fee_earners()):
        return chosen
    sole = default_fee_earner()
    return sole.id if sole is not None else None


def _fcouncil(v):
    """A council's id, or nothing. An id that is not a council on record is
    refused rather than stored, so one cannot be invented by editing the
    request."""
    raw = str(v or '').strip()
    if not raw.isdigit():
        return None
    return int(raw) if Council.query.get(int(raw)) else None


def _ftext(v):
    v = (v or '').strip()
    return v or None


def _fbool(v):
    """A tickbox. Anything that reads as off is off.

    An unticked box sends nothing at all, so the page pairs it with a hidden
    field of the same name — otherwise apply_form_fields would skip the key
    and the box could be ticked but never unticked.
    """
    return str(v or '').strip().lower() in ('1', 'true', 'on', 'yes')


def apply_form_fields(obj, form, fields):
    """Write form values onto a record, skipping anything the form did not send.

    Record pages are editable in place and post only the fields shown on that
    page, so a save must never blank a column simply because this page does not
    display it. Each entry is (attribute, form key, converter).
    """
    for attr, key, conv in fields:
        if key in form:
            setattr(obj, attr, conv(form.get(key)) if conv else form.get(key))


ORGANISATION_FIELDS = [
    ('fee_earner_id',      'fee_earner_id',      _fid),
    ('name',               'name',               None),
    ('trading_name',       'trading_name',       _ftext),
    ('legal_name',         'legal_name',         _ftext),
    ('fee_earner',         'fee_earner',         _ftext),
    ('source',             'source',             _ftext),
    ('phone',              'phone',              _ftext),
    ('email',              'email',              _ftext),
    ('website',            'website',            _ftext),
    ('address',            'address',            _ftext),
    ('postcode',           'postcode',           _ftext),
    ('registered_address', 'registered_address', _ftext),
    ('trading_address',    'trading_address',    _ftext),
    ('company_number',     'company_number',     _ftext),
    ('vat_number',         'vat_number',         _ftext),
    ('companies_house_status', 'companies_house_status', _ftext),
    ('incorporated_on',    'incorporated_on',    _parse_date),
    ('nature_of_business', 'nature_of_business', _ftext),
    # What the business does. Free text is accepted but the form offers the
    # list, because the icon only matches a spelling it knows.
    ('business_category',  'business_category',  _ftext),
    ('notes',              'notes',              _ftext),
]

# Held back behind a permission: what a company had to prove about itself, and
# what it is billed.
ORGANISATION_COMPLIANCE_FIELDS = [
    ('aml_status',         'aml_status',         _ftext),
    ('aml_reviewed_on',    'aml_reviewed_on',    _parse_date),
    ('beneficial_owners',  'beneficial_owners',  _ftext),
    ('verification_notes', 'verification_notes', _ftext),
    ('accounts_contact',   'accounts_contact',   _ftext),
    ('accounts_email',     'accounts_email',     _ftext),
    ('invoice_address',    'invoice_address',    _ftext),
    ('payment_terms',      'payment_terms',      _ftext),
    ('vat_status',         'vat_status',         _ftext),
    ('accounts_notes',     'accounts_notes',     _ftext),
]


CONTACT_FIELDS = [
    ('fee_earner_id',      'fee_earner_id',      _fid),
    ('first_name',        'first_name',        None),
    ('last_name',         'last_name',         None),
    ('job_title',         'job_title',         _ftext),
    ('address',           'address',           _ftext),
    ('postcode',          'postcode',          _ftext),
    ('phone',             'phone',             _ftext),
    ('mobile',            'mobile',            _ftext),
    ('email',             'email',             _ftext),
    ('notes',             'notes',             _ftext),
    ('req_category',      'req_category',      _ftext),
    ('req_property_type', 'req_property_type', _ftext),
    ('req_use_class',     'req_use_class',     _ftext),
    ('req_area',          'req_area',          _ftext),
    ('req_size_min',      'req_size_min',      _fnum),
    ('req_size_max',      'req_size_max',      _fnum),
    ('req_budget_min',    'req_budget_min',    _fnum),
    ('req_budget_max',    'req_budget_max',    _fnum),
    ('req_budget_unit',   'req_budget_unit',   _ftext),
    ('req_notes',         'req_notes',         _ftext),
    ('req_status',        'req_status',        _ftext),
    ('req_use',           'req_use',           _ftext),
    ('preferred_move_in', 'preferred_move_in', _parse_date),
    ('lease_length',      'lease_length',      _ftext),
    ('assigned_agent',    'assigned_agent',    _ftext),
    ('last_contact_date', 'last_contact_date', _parse_date),
    ('next_follow_up',    'next_follow_up',    _parse_date),
]


TRANSACTION_FIELDS = [
    ('next_call',          'next_call',          _parse_date),
    ('next_call_note',     'next_call_note',     _ftext),
    ('target_completion',  'target_completion',  _parse_date),
    ('fee_earner_id',      'fee_earner_id',      _fid),
    ('reference',          'reference',          _ftext),
    ('status',             'status',             _ftext),
    ('fee_earner',         'fee_earner',         _ftext),
    ('client',             'client',             _ftext),
    # Only read where the instruction does not settle it; _apply_transaction_kind
    # puts it back afterwards where it does.
    ('transaction_type',   'transaction_type',   transaction_kind),
    ('tenure_type',        'tenure_type',        _ftext),
    ('transaction_date',   'transaction_date',   _parse_date),
    ('vendor',             'vendor',             _ftext),
    ('purchaser',          'purchaser',          _ftext),
    ('landlord',           'landlord',           _ftext),
    ('tenant',             'tenant',             _ftext),
    ('value',              'value',              _fnum),
    ('rent_pa',            'rent_pa',            _fnum),
    ('agreed_value',       'agreed_value',       _fnum),
    ('fee_type',           'fee_type',           _ftext),
    ('fee_percent',        'fee_percent',        _fnum),
    ('fixed_fee',          'fixed_fee',          _fnum),
    ('vat_rate',           'vat_rate',           _fnum),
    ('invoice_number',     'invoice_number',     _ftext),
    ('invoice_date',       'invoice_date',       _parse_date),
    ('payment_due_date',   'payment_due_date',   _parse_date),
    ('completion_date',    'completion_date',    _parse_date),
    ('agreement_type',     'agreement_type',     _ftext),
    ('commission_invoiced', 'commission_invoiced', _fnum),
    ('client_solicitor_contact_id', 'client_solicitor_contact_id', _fid),
    ('other_solicitor_contact_id',  'other_solicitor_contact_id',  _fid),
    ('expected_completion_date', 'expected_completion_date', _parse_date),
    ('terms_agreed_date',  'terms_agreed_date',  _parse_date),
    ('solicitors_instructed_date', 'solicitors_instructed_date', _parse_date),
    ('lease_start',        'lease_start',        _parse_date),
    ('lease_end',          'lease_end',          _parse_date),
    ('break_clause',       'break_clause',       _ftext),
    ('next_break_date',    'next_break_date',    _parse_date),

    ('client_solicitor',       'client_solicitor',       _ftext),
    ('client_solicitor_firm',  'client_solicitor_firm',  _ftext),
    ('client_solicitor_email', 'client_solicitor_email', _ftext),
    ('client_solicitor_phone', 'client_solicitor_phone', _ftext),
    ('other_solicitor',        'other_solicitor',        _ftext),
    ('other_solicitor_firm',   'other_solicitor_firm',   _ftext),
    ('other_solicitor_email',  'other_solicitor_email',  _ftext),
    ('other_solicitor_phone',  'other_solicitor_phone',  _ftext),
    ('notes',              'notes',              _ftext),
]


PROJECT_FIELDS = [
    ('fee_earner_id',      'fee_earner_id',      _fid),
    ('client_contact_id',  'client_contact_id',  _fcontact),
    ('name',                 'name',                 None),
    # project_ref is deliberately absent: assigned once at creation and
    # read-only everywhere thereafter, so a posted value cannot change it.
    ('status',               'status',               _ftext),
    ('fee_earner',           'fee_earner',           _ftext),
    ('client',               'client',               _ftext),
    ('instruction_date',     'instruction_date',     _parse_date),
    ('notes',                'notes',                _ftext),
    ('instruction_type',     'instruction_type',     _ftext),
    ('available_from',       'available_from',       _parse_date),
    ('next_call',            'next_call',            _parse_date),
    ('client_phone',         'client_phone',         _ftext),
    ('client_mobile',        'client_mobile',        _ftext),
    ('client_email',         'client_email',         _ftext),
    ('key_contact',          'key_contact',          _ftext),
    ('landlord_name',        'landlord_name',        _ftext),
    ('agent_assigned',       'agent_assigned',       _ftext),
    ('location_description', 'location_description', _ftext),
    ('fee_percent',          'fee_percent',          _fnum),
    ('fee_fixed',            'fee_fixed',            _fnum),
]


PROPERTY_FIELDS = [
    ('client_contact_id',  'client_contact_id',  _fcontact),
    ('council_id',       'council_id',       _fcouncil),
    ('address',          'address',          None),
    ('property_type',    'property_type',    _ftext),
    ('area',             'area',             _ftext),
    ('size',             'size',             _fnum),
    ('measurement_type', 'measurement_type', _ftext),
    ('description',      'description',      _ftext),
    ('residential_use',  'residential_use',  _ftext),
    ('use_class',        'use_class',        _ftext),
    ('beds',             'beds',             _fint),
    ('baths',            'baths',            _fint),
]


ENQUIRY_FIELDS = [
    ('subject',             'subject',             None),
    ('enquiry_type',        'enquiry_type',        _ftext),
    ('status',              'status',              _ftext),
    ('source',              'source',              _ftext),
    ('fee_earner',          'fee_earner',          _ftext),
    ('priority',            'priority',            _ftext),
    ('preferred_contact',   'preferred_contact',   _ftext),
    ('received_date',       'received_date',       _parse_date),
    ('caller_name',         'caller_name',         _ftext),
    ('caller_company',      'caller_company',      _ftext),
    ('caller_phone',        'caller_phone',        _ftext),
    ('caller_email',        'caller_email',        _ftext),
    ('notes',               'notes',               _ftext),
    ('req_category',        'req_category',        _ftext),
    ('req_property_type',   'req_property_type',   _ftext),
    ('req_use_class',       'req_use_class',       _ftext),
    ('req_area',            'req_area',            _ftext),
    ('req_tenure',          'req_tenure',          _ftext),
    ('req_occupation_date', 'req_occupation_date', _parse_date),
    ('req_size_min',        'req_size_min',        _fnum),
    ('req_size_max',        'req_size_max',        _fnum),
    ('req_budget_min',      'req_budget_min',      _fnum),
    ('req_budget_max',      'req_budget_max',      _fnum),
    ('req_budget_unit',     'req_budget_unit',     _ftext),
    ('req_notes',           'req_notes',           _ftext),
    ('next_action',         'next_action',         _ftext),
    ('next_call_date',      'next_call_date',      _parse_date),
    ('next_follow_up',      'next_follow_up',      _parse_date),
    ('last_contact_date',   'last_contact_date',   _parse_date),
]

# Which record each enquiry is linked to. Kept apart from the plain fields
# because an empty box means "no link", not "leave it alone".
ENQUIRY_LINKS = ['property_id', 'contact_id', 'organisation_id', 'project_id']


# What kind of enquiry this is — the field the register is organised around.
# It covers both sides of the agency: people looking for space, and people
# with space to let or sell.
INQUIRY_TYPES = [
    'Tenant — Looking to Rent',
    'Buyer — Looking to Buy',
    'Landlord — Looking to Let',
    'Owner/Vendor — Looking to Sell',
    'Valuation',
    'Existing Client',
    'General Inquiry',
    'Other',
]

# What the CRM used to offer. Nothing is rewritten — an old enquiry keeps the
# type it was filed under, and that value is still offered on its own record so
# saving it does not silently change it. Valuation has been promoted back to
# the live list above, so the older valuations file under the same heading as
# the new ones rather than under a heading of their own.
INQUIRY_TYPES_LEGACY = [
    'Lease Advisory', 'Agency — Letting', 'Agency — Sale',
    'Building Consultancy', 'Business Rates', 'Rent Review', 'Lease Renewal',
]

# Which set of questions an enquiry of each type is worth asking. Somebody
# looking for space is asked what they want; somebody with space is asked what
# they have; a valuation is asked about the property and why. The key is put on
# the option itself so the page never has to match on the wording of a type.
ENQUIRY_TYPE_KEYS = {
    'Tenant — Looking to Rent': 'tenant',
    'Buyer — Looking to Buy': 'buyer',
    'Landlord — Looking to Let': 'landlord',
    # 'seller', not 'vendor': the side names here are the ones SIDES uses and
    # CONTACT_TYPES holds. Two names for the one side is how the form came to
    # ask for a Seller and be handed nothing.
    'Owner/Vendor — Looking to Sell': 'seller',
    'Valuation': 'valuation',
    'Agency — Letting': 'tenant',
    'Agency — Sale': 'buyer',
}


def enquiry_type_key(value):
    """The set of questions this type calls for, or '' for the general ones."""
    return ENQUIRY_TYPE_KEYS.get((value or '').strip(), '')

# Portal leads arrive as one of these two; they map onto the new list so a
# Zoopla or Rightmove enquiry files itself under the right heading.
PORTAL_TYPE_MAP = {
    'Agency — Letting': 'Tenant — Looking to Rent',
    'Agency — Sale': 'Buyer — Looking to Buy',
}


# ── Which side of the market somebody is on ─────────────────────────────────
# One vocabulary for the whole CRM: Landlord, Tenant, Buyer, Seller. A lead off
# the website, the enquiry it files, the contact it creates and the role that
# contact is given all use it, so the register, the contact book, the applicant
# lists and the transactions agree about what somebody is.
#
# CONTACT_TYPES holds the same four names, and LOOKING_FOR already says which
# of them are looking and at what. This is the one place that decides which of
# the four a website enquiry belongs to.

SIDES = {
    #  side      enquiry type                     contact type
    'tenant':    ('Tenant — Looking to Rent',        'Tenant'),
    'buyer':     ('Buyer — Looking to Buy',          'Buyer'),
    'landlord':  ('Landlord — Looking to Let',       'Landlord'),
    'seller':    ('Owner/Vendor — Looking to Sell',  'Seller'),
    'valuation': ('Valuation',                       None),
}

# What the enquirer picked on the website's own form. Commercial Agency is
# taken as somebody looking for space, which is what it has always meant here.
# Management is a landlord: it is their property we would be managing.
# Residential Agency says nothing about which side, so it is not guessed at.
WEBSITE_INTEREST_SIDES = {
    'commercial agency':  'tenant',
    'management':         'landlord',
    'letting my property': 'landlord',
    'selling my property': 'seller',
    'property valuation':  'valuation',
    'valuation':           'valuation',
}

# The website's form offers none of the owner-side choices yet, so somebody
# with a property to let or sell arrives as a General Enquiry with their
# reason written out. These read it. Deliberately narrow: each needs the
# possessive, so "looking to rent a shop" is not read as a landlord.
MESSAGE_SIDES = [
    (r'\b(sell|selling|dispose of)\s+(my|our)\b',                'seller'),
    (r'\b(let|letting|rent out|renting out)\s+(my|our)\b',       'landlord'),
    (r'\b(value|valuation of|appraise)\s+(my|our)\b',            'valuation'),
    (r'\b(my|our)\s+(property|building|unit|shop|office)\b.*\b(let|sell|valu)', 'landlord'),
    (r'\bi\s+am\s+(a\s+)?landlord\b',                            'landlord'),
    (r'\bvaluation\b',                                           'valuation'),
]


def instruction_side(instruction_type):
    """Whether an instruction is a letting or a sale — 'tenant' or 'buyer'.

    Named for the side the ENQUIRER is on, not the side the instruction is on:
    somebody enquiring about a To Let unit is a tenant, not a landlord.
    """
    text = (instruction_type or '').lower()
    if 'to let' in text:
        return 'tenant'
    if 'for sale' in text:
        return 'buyer'
    return None


def classify_website_enquiry(interest=None, transaction=None,
                             instruction=None, message=None):
    """Which side a website enquiry is on, as (enquiry type, contact type).

    Decided from the strongest signal available, in this order:

      1. the instruction the enquiry is actually about. An enquiry on a To Let
         unit is a tenant and one on a For Sale unit is a buyer, whatever was
         picked on the form — the property is the fact, the dropdown is a guess;
      2. the transaction the listing page was showing, where the property
         itself could not be matched;
      3. what the enquirer chose on the form;
      4. what they wrote, which is the only way an owner-side enquiry can be
         recognised while the website's form offers no choice for one.

    A general enquiry that says nothing about a side is filed as a general
    enquiry. Guessing at one would put somebody in the register as a tenant
    who then has to be corrected by hand, which is the thing this is for.
    """
    side = (instruction_side(instruction)
            or instruction_side(transaction)
            or {'let': 'tenant', 'sale': 'buyer'}.get(
                (transaction or '').strip().lower())
            or WEBSITE_INTEREST_SIDES.get((interest or '').strip().lower()))

    if not side:
        text = ' '.join((message or '').lower().split())
        for pattern, found in MESSAGE_SIDES:
            if re.search(pattern, text):
                side = found
                break

    if not side:
        return 'General Inquiry', None
    return SIDES[side]


def inquiry_type_options(current=None):
    """The types to offer, plus whatever this record already holds.

    An enquiry filed years ago under "Rent Review" still shows Rent Review,
    so opening and saving it cannot quietly reclassify it.
    """
    options = list(INQUIRY_TYPES)
    if current and current not in options:
        options.append(current)
    return options


app.jinja_env.globals['INQUIRY_TYPES'] = INQUIRY_TYPES
app.jinja_env.globals['inquiry_type_options'] = inquiry_type_options
app.jinja_env.globals['enquiry_type_key'] = enquiry_type_key


def enquiry_subject(enquiry_type, prop):
    """The subject line an enquiry gets when nobody has written one.

    Built from the enquiry type and the property, so "Agency — Letting" about
    57B New Kings Road reads as one line in the list.
    """
    etype = (enquiry_type or '').strip() or 'Enquiry'
    where = property_address(prop)
    return f'{etype} — {where}' if where else etype


def _save_enquiry_from_form(e, form):
    """Apply an inline edit to an enquiry, sending back only what was shown."""
    apply_form_fields(e, form, ENQUIRY_FIELDS)
    for key in ENQUIRY_LINKS:
        if key in form:
            setattr(e, key, _fint(form.get(key)))

    # A project carries its own property, so linking one is enough.
    if 'project_id' in form and e.project_id:
        project = Project.query.get(e.project_id)
        if project is not None:
            e.property_id = project.property_id

    # The organisation on an enquiry is the ENQUIRER's. If they are on record
    # with a company and none was given, use theirs.
    if e.contact_id and not e.organisation_id:
        who = Contact.query.get(e.contact_id)
        if who is not None:
            e.organisation_id = getattr(who, 'organisation_id', None)
    # An empty subject is filled in from the type and property, the same way
    # the new-enquiry form does it as you type.
    if not (e.subject or '').strip():
        e.subject = enquiry_subject(e.enquiry_type, e.linked_property)
    # The applicant's number and address are the contact's own, but they are
    # shown and corrected here, so write them back to the contact record.
    if e.contact:
        for attr in ('mobile', 'email'):
            key = f'contact_{attr}'
            if key in form:
                setattr(e.contact, attr, _ftext(form.get(key)))


def _save_contact_from_form(contact, form):
    apply_form_fields(contact, form, CONTACT_FIELDS)
    if 'organisation_id' in form:
        raw = form.get('organisation_id')
        contact.organisation_id = int(raw) if raw else None
    if 'status' in form:
        _apply_status(form.get('status'), contact=contact)
    if 'contact_type' in form:
        # A dropdown offering four values is not a guarantee that four values
        # arrive, so the list is checked here. An older label the record
        # already holds is allowed through, so opening and saving somebody
        # filed years ago as a "Client" does not blank their type.
        chosen = (form.get('contact_type') or '').strip()
        if chosen in contact_type_options(contact.contact_type):
            contact.contact_type = chosen or None
        elif not chosen:
            contact.contact_type = None
        sync_type_to_role(contact)
    # Tags arrive as one comma-separated box, and are normalised on the way in
    # so "key account" and "Key Account" do not become two different tags.
    if 'tags' in form:
        set_contact_tags(contact, parse_tags(form.get('tags')))


def _back_to(default_endpoint, **kw):
    """Return to the page the form was submitted from, when it says where."""
    nxt = request.form.get('next') or request.args.get('next') or ''
    if nxt.startswith('/') and not nxt.startswith('//'):
        return redirect(nxt)
    return redirect(url_for(default_endpoint, **kw))


@app.route('/contacts/<int:id>/delete', methods=['POST'])
@requires('delete')
def contact_delete(id):
    contact = Contact.query.get_or_404(id)
    return delete_record(contact, 'Contact', 'contacts_list')


@app.route('/contacts/<int:id>/status', methods=['POST'])
def contact_set_status(id):
    """Inline status change from the contact record header (no separate page)."""
    contact = Contact.query.get_or_404(id)
    if _apply_status(request.form.get('status'), contact=contact):
        db.session.commit()
        flash(f'Status updated to {contact.status}.', 'success')
    return redirect(request.referrer or url_for('contact_detail', id=contact.id))


@app.route('/contacts/<int:id>/activity', methods=['POST'])
def contact_add_activity(id):
    """Log an interaction / note to the contact's activity history."""
    contact = Contact.query.get_or_404(id)
    body = (request.form.get('body') or '').strip()
    if body:
        kind = request.form.get('kind') or 'note'
        _log_activity(kind, body=body, contact=contact)
        if kind == 'interaction':
            contact.last_contact_date = date.today()
        db.session.commit()
        flash('Activity logged.', 'success')
    return redirect(url_for('contact_detail', id=contact.id) + '#activity')


@app.route('/organisations/<int:id>/status', methods=['POST'])
def organisation_set_status(id):
    """Inline status change from the organisation record header."""
    org = Organisation.query.get_or_404(id)
    if _apply_status(request.form.get('status'), organisation=org):
        db.session.commit()
        flash(f'Status updated to {org.status}.', 'success')
    return redirect(request.referrer or url_for('organisation_detail', id=org.id))


# ── Enquiries ─────────────────────────────────────────────────────────────────

# The working states an enquiry passes through, as shown on the filter bar.
# These sit on top of the existing stage pipeline rather than replacing it.
ENQUIRY_BUCKETS = [
    ('new',       'New'),
    ('contacted', 'Contacted'),
    ('qualified', 'Qualified'),
    ('viewing',   'Viewing arranged'),
    ('offer',     'Offer made'),
    ('closed',    'Closed'),
    ('archived',  'Archived'),
]


def enquiry_bucket(e):
    """Which of the filter bar's states this enquiry is currently in."""
    if e.archived:
        return 'archived'
    stage = e.stage or 'Enquiry Received'
    if (stage in ENQUIRY_STAGES_CLOSED or stage == 'Heads of Terms Signed'
            or e.status in ('Won', 'Lost')):
        return 'closed'
    if stage in ('Offer Received', 'Terms Agreed', 'Heads of Terms Issued'):
        return 'offer'
    if stage in ('Viewing Arranged', 'Viewing Completed'):
        return 'viewing'
    if stage == 'Qualified':
        return 'qualified'
    if e.last_contact_date:
        return 'contacted'
    return 'new'


ENQUIRY_BUCKET_LABELS = dict(ENQUIRY_BUCKETS)
app.jinja_env.globals['enquiry_state'] = enquiry_bucket
app.jinja_env.globals['enquiry_state_label'] = lambda key: ENQUIRY_BUCKET_LABELS.get(key, key)


def _enquiry_haystack(e):
    """Everything the search box should look through for one enquiry."""
    bits = [e.subject, e.enquiry_type, e.fee_earner, e.source, e.notes,
            e.req_area, e.next_action]
    if e.contact:
        bits.append(e.contact.full_name)
        bits += [e.contact.email, e.contact.mobile, e.contact.phone]
    if e.organisation:
        bits.append(e.organisation.name)
    if e.linked_property:
        bits += [e.linked_property.address, e.linked_property.postcode]
    if e.linked_project:
        bits += [e.linked_project.project_ref, e.linked_project.name]
    bits.append(e.property_ref_received)
    return ' '.join(b for b in bits if b).lower()


# Panel colours, kept away from the brand red so status never reads as an alert.
ENQUIRY_CHART_COLOURS = ['#c9992b', '#1c3160', '#2f8f83', '#7b4b8a', '#4a5568',
                         '#5b8c5a', '#b06a3b', '#8a939f']


def _slice_counts(rows, colours=ENQUIRY_CHART_COLOURS):
    """Turn {label: count} into ring segments, largest first, with angles."""
    total = sum(rows.values()) or 0
    out, offset = [], 0.0
    for i, (label, count) in enumerate(sorted(rows.items(), key=lambda kv: -kv[1])):
        share = (count / total * 100) if total else 0
        out.append({'label': label, 'count': count, 'pct': round(share),
                    'dash': round(share, 2), 'offset': round(offset, 2),
                    'colour': colours[i % len(colours)]})
        offset += share
    return out


def _enquiry_overview(enqs, today):
    """The figures behind the summary panels at the top of the Enquiries page.

    Everything is counted from the enquiries currently in view, so the panels
    always describe the same set as the list underneath them.
    """
    ids = [e.id for e in enqs]
    total = len(enqs)

    # Received per day over the last month, split into worked and overdue.
    days, by_day = [], {}
    for e in enqs:
        on = e.received_date or (e.created_at.date() if e.created_at else None)
        if on and (today - on).days < 30 and on <= today:
            slot = by_day.setdefault(on, {'ok': 0, 'late': 0})
            late = e.next_follow_up and e.next_follow_up < today and not e.archived
            slot['late' if late else 'ok'] += 1
    for i in range(29, -1, -1):
        d = today - timedelta(days=i)
        slot = by_day.get(d, {'ok': 0, 'late': 0})
        days.append({'date': d, 'label': d.strftime('%-d %b'),
                     'ok': slot['ok'], 'late': slot['late'],
                     'total': slot['ok'] + slot['late']})
    peak = max([d['total'] for d in days] or [0]) or 1

    buckets = {key: 0 for key, _ in ENQUIRY_BUCKETS}
    for e in enqs:
        buckets[enquiry_bucket(e)] += 1

    matched   = sum(1 for e in enqs if e.property_id)
    contacted = sum(1 for e in enqs if e.last_contact_date)
    overdue   = sum(1 for e in enqs if e.next_follow_up and e.next_follow_up < today
                    and not e.archived)

    # Viewings and conversions were counted from the stage alone, which is a
    # field somebody has to advance by hand. A viewing booked in the diary and
    # an enquiry that became a deal are both recorded elsewhere, and neither
    # was being read -- so the dashboard said none had happened.
    #
    # Counted per enquiry, not per event: an applicant shown three properties
    # is one enquiry that reached a viewing.
    viewed_ids = set()
    if ids:
        viewed_ids = {row[0] for row in db.session.query(DiaryEvent.enquiry_id)
                      .filter(DiaryEvent.enquiry_id.in_(ids),
                              DiaryEvent.event_type == 'viewing').all()
                      if row[0]}

    # A conversion is a deal, not a conversation: the enquiry's instruction has
    # to carry a transaction that counts towards the firm's figures.
    converted_ids = set()
    project_ids = {e.project_id for e in enqs if e.project_id}
    if project_ids:
        live = {t.project_id for t in Transaction.query.filter(
            Transaction.project_id.in_(project_ids)).all()
            if t.counts_towards_totals}
        converted_ids = {e.id for e in enqs if e.project_id in live}

    viewings  = sum(1 for e in enqs
                    if e.id in viewed_ids
                    or e.stage in ('Viewing Arranged', 'Viewing Completed'))
    converted = sum(1 for e in enqs
                    if e.id in converted_ids
                    or e.stage == 'Heads of Terms Signed' or e.status == 'Won')
    terms     = sum(1 for e in enqs
                    if e.stage in ('Terms Agreed', 'Heads of Terms Issued')
                    or e.id in converted_ids)

    # What follow-up performance is actually about: who is waiting, what is due
    # and what has slipped. How many emails were exchanged is activity, not
    # performance, and it lives on the enquiry record.
    awaiting = sum(1 for e in enqs
                   if not e.last_contact_date and not e.archived
                   and enquiry_bucket(e) not in ('closed', 'archived'))
    due_today = sum(1 for e in enqs
                    if e.next_follow_up == today and not e.archived)

    # Correspondence, counted in one go rather than per enquiry.
    notes = emails = 0
    if ids:
        rows = (db.session.query(EnquiryNote.direction, db.func.count(EnquiryNote.id))
                .filter(EnquiryNote.enquiry_id.in_(ids))
                .group_by(EnquiryNote.direction).all())
        for direction, count in rows:
            if direction in ('inbound', 'outbound'):
                emails += count
            else:
                notes += count

    def panel(title, rows, foot_label, foot_value):
        top = max([r[1] for r in rows] or [0]) or 1
        return {'title': title, 'foot_label': foot_label, 'foot_value': foot_value,
                'rows': [{'label': l, 'count': c, 'width': round(c / top * 100)}
                         for l, c in rows]}

    def rate(part):
        return f'{round(part / total * 100)}%' if total else '—'

    look_for = {}
    for e in enqs:
        key = (e.req_use_class or e.req_property_type or e.req_category or '').strip()
        look_for[key.title() if key else 'Not specified'] = \
            look_for.get(key.title() if key else 'Not specified', 0) + 1

    sources = {}
    for e in enqs:
        key = (e.source or 'Direct').strip()
        sources[key] = sources.get(key, 0) + 1

    return {
        'total': total,
        'days': days, 'peak': peak,
        'buckets': buckets,
        'panels': [
            panel('Enquiry Overview',
                  [('Enquiries received', total),
                   ('Matched to a property', matched),
                   ('Contact made', contacted)],
                  'Matched to a property', rate(matched)),
            panel('Applicant Pipeline',
                  [('Contact made', contacted),
                   ('Viewing arranged', viewings),
                   ('Terms Agreed', terms),
                   ('Converted', converted)],
                  'Conversion rate', rate(converted)),
            panel('Follow-up Performance',
                  [('Awaiting first response', awaiting),
                   ('Follow-ups due today', due_today),
                   ('Follow-ups overdue', overdue),
                   ('Notes and calls logged', notes)],
                  'Followed up on time', rate(contacted - overdue) if total else '—'),
        ],
        'rings': [
            {'title': 'Applicant Requirements', 'slices': _slice_counts(look_for)},
            {'title': 'Enquiry Sources', 'slices': _slice_counts(sources)},
        ],
    }


@app.route('/enquiries')
def enquiries_list():
    today = date.today()
    args = request.args
    q           = args.get('q', '').strip()
    bucket      = args.get('bucket', '')
    status      = args.get('status', '')            # kept: older links still use it
    source      = args.get('source', '')
    etype       = args.get('type', '')
    negotiator  = args.get('negotiator', '')
    property_id = _fint(args.get('property_id'))
    from_date   = _parse_date(args.get('from'))
    to_date     = _parse_date(args.get('to'))
    followup    = args.get('followup', '')
    unit        = args.get('unit', '')

    # Newest first by the date it came in, falling back to when it was keyed.
    everything = Enquiry.query.all()
    everything.sort(key=lambda e: (e.received_date or date.min,
                                   e.created_at or datetime.min), reverse=True)

    def keep(e, skip_bucket=False):
        if q and q.lower() not in _enquiry_haystack(e):
            return False
        if status and e.status != status:
            return False
        if source and (e.source or 'Direct') != source:
            return False
        if etype and e.enquiry_type != etype:
            return False
        if negotiator and e.fee_earner != negotiator:
            return False
        if property_id and e.property_id != property_id:
            return False
        on = e.received_date or (e.created_at.date() if e.created_at else None)
        if from_date and (on is None or on < from_date):
            return False
        if to_date and (on is None or on > to_date):
            return False
        if followup == 'due' and not (e.next_follow_up and e.next_follow_up <= today):
            return False
        if followup == 'overdue' and not (e.next_follow_up and e.next_follow_up < today):
            return False
        if followup == 'none' and e.next_follow_up:
            return False
        if unit == 'unmatched' and not e.unit_unmatched:
            return False
        if not skip_bucket:
            if bucket:
                if enquiry_bucket(e) != bucket:
                    return False
            elif e.archived:
                return False        # archived stays out of the working list
        return True

    enquiries = [e for e in everything if keep(e)]
    # The chip counts describe what each chip would show, so they ignore the
    # chip currently pressed but respect every other filter.
    chip_pool = [e for e in everything if keep(e, skip_bucket=True)]
    counts = {key: 0 for key, _ in ENQUIRY_BUCKETS}
    for e in chip_pool:
        counts[enquiry_bucket(e)] += 1

    overview = _enquiry_overview(enquiries, today)
    overview['buckets'] = counts

    filters_on = any([q, bucket, status, source, etype, negotiator, property_id,
                      from_date, to_date, followup, unit])

    return render_template(
        'crm/enquiries_list.html',
        enquiries=enquiries, overview=overview, today=today,
        selected_id=_fint(args.get('selected')),
        buckets=ENQUIRY_BUCKETS, counts=counts, filters_on=filters_on,
        q=q, bucket=bucket, status=status, source=source, type_=etype,
        negotiator=negotiator, property_id=property_id, followup=followup,
        unit=unit,
        from_date=args.get('from', ''), to_date=args.get('to', ''),
        all_sources=sorted({(e.source or 'Direct') for e in everything}),
        all_types=sorted({e.enquiry_type for e in everything if e.enquiry_type}),
        all_negotiators=sorted({e.fee_earner for e in everything if e.fee_earner}),
        all_properties=Property.query.order_by(Property.address).all(),
    )


def _parse_enquiry_form(form, e=None):
    def pd(v): return datetime.strptime(v, '%Y-%m-%d').date() if v else None
    def pf(v): return float(v.replace(',','')) if v and v.strip() else None
    def pi(v): return int(v) if v else None

    # The links are set where a form offers them and left alone where it does
    # not. The enquiry form stopped asking which project, contact and
    # organisation an enquiry belongs to; without this, saving an edit from
    # that form would clear links the enquiry already had.
    offers_links = any(k in form for k in
                       ('project_id', 'property_id', 'contact_id', 'organisation_id'))
    if not offers_links:
        links = {}
        property_id = e.property_id if e else None
        return _enquiry_fields(form, e, links, property_id, pd, pf)

    # The enquiry is filed against a project. Its property comes from that
    # project rather than being asked for a second time — the same
    # relationship typed twice is how the two drift apart.
    project_id = pi(form.get('project_id'))
    project = Project.query.get(project_id) if project_id else None
    property_id = project.property_id if project else pi(form.get('property_id'))

    contact_id = pi(form.get('contact_id'))
    organisation_id = pi(form.get('organisation_id'))
    # Where the enquirer is already on record with a company, use theirs.
    # This field is the enquirer's organisation — never Cowan & Rutter's, and
    # never the organisation on the project being asked about.
    if contact_id and not organisation_id:
        who = Contact.query.get(contact_id)
        if who is not None:
            organisation_id = getattr(who, 'organisation_id', None)

    links = dict(property_id=property_id, contact_id=contact_id,
                 organisation_id=organisation_id, project_id=project_id)
    return _enquiry_fields(form, e, links, property_id, pd, pf)


def _enquiry_fields(form, e, links, property_id, pd, pf):
    """Everything an enquiry form sets, links apart.

    Split out because a form that offers no links still sets all of this, and
    the two callers must not drift into setting different things.
    """
    fields = dict(
        # Never typed. Built from the type and the property so the list still
        # reads as one line per enquiry, and kept on the record for the older
        # enquiries and the reports that still refer to it.
        subject=enquiry_subject(form.get('enquiry_type'),
                                Property.query.get(property_id) if property_id else None),
        enquiry_type=form.get('enquiry_type'),
        status=form.get('status', 'Open'),
        **links,
        fee_earner_id=_fid(form.get('fee_earner_id')),
        received_date=pd(form.get('received_date')),
        last_contact_date=pd(form.get('last_contact_date')),
        next_follow_up=pd(form.get('next_follow_up')),
        notes=form.get('notes'),
        req_size_min=pf(form.get('req_size_min')),
        req_size_max=pf(form.get('req_size_max')),
        req_budget_min=pf(form.get('req_budget_min')),
        req_budget_max=pf(form.get('req_budget_max')),
        # 'pa' only where a budget was actually given. It used to default
        # unconditionally, so every enquiry carried a basis for a budget it
        # did not have — which read as "per annum" on the record and, worse,
        # left nothing blank for the property's own basis to fill, so a
        # £1,500 pcm shop produced a £1,200–£1,900 PER ANNUM budget and
        # matched nothing at all. A basis with no figure says nothing.
        req_budget_unit=(form.get('req_budget_unit')
                         or ('pa' if (form.get('req_budget_min')
                                      or form.get('req_budget_max')) else None)),
        req_use_class=form.get('req_use_class') or None,
        req_category=form.get('req_category') or None,
        # A column since the requirements were added, and never once written:
        # the form did not offer it and nothing else set it, so the matcher's
        # type check could not fire. Derived from the property now, and
        # editable here.
        req_property_type=form.get('req_property_type') or None,
        req_area=form.get('req_area') or None,
        req_tenure=form.get('req_tenure') or None,
        req_occupation_date=pd(form.get('req_occupation_date')),
        req_notes=form.get('req_notes') or None,
        # Typed in as the caller gives them. Only what the form actually showed
        # for this type is sent, so nothing is stored against an enquiry that
        # was never asked the question.
        caller_name=form.get('caller_name') or None,
        caller_company=form.get('caller_company') or None,
        caller_phone=form.get('caller_phone') or None,
        caller_email=form.get('caller_email') or None,
    )
    if e:
        for k, v in fields.items(): setattr(e, k, v)
    return fields


def _enquiry_contacts():
    """Everyone an enquiry could be from, by surname.

    Not filtered to the enquiry's own type. A landlord can ring about a shop
    to rent, and a list that hid them would send somebody off to make a second
    record of a person the CRM already holds. The type is shown beside each
    name instead, so the right one is easy to pick out.
    """
    return Contact.query.order_by(Contact.last_name, Contact.first_name).all()


def _enquiry_contact(form, enquiry_type):
    """The person an enquiry is from: one already on the book, or a new one.

    The enquiry type has already established which side of the market they are
    on, so a contact made here is given that type without being asked again —
    a tenant enquiry makes a Tenant. The type is only ever filled in, never
    changed: somebody already recorded as a Landlord stays one, whatever they
    are ringing about today.

    Returns the Contact, or None where no choice was made.
    """
    kind = SIDES.get(enquiry_type_key(enquiry_type), (None, None))[1]

    def settle(contact):
        """Give them the type and the role the enquiry establishes, if blank."""
        if contact is not None and kind and not (contact.contact_type or '').strip():
            contact.contact_type = kind
            sync_type_to_role(contact)
        return contact

    mode = (form.get('contact_mode') or '').strip()
    if mode == 'existing':
        cid = _fint(form.get('contact_id'))
        return settle(Contact.query.get(cid) if cid else None)
    if mode != 'new':
        return None

    name  = (form.get('caller_name')  or '').strip()
    email = (form.get('caller_email') or '').strip() or None
    phone = (form.get('caller_phone') or '').strip() or None
    if not name and not email:
        return None                 # nothing to make a contact from

    # Somebody already on the book at this address is that person, not a
    # second copy of them.
    if email:
        already = Contact.query.filter(
            db.func.lower(Contact.email) == email.lower()).first()
        if already is not None:
            if phone and not already.phone:
                already.phone = phone
            return settle(already)

    first, _, last = name.partition(' ')
    # Their company is linked where the CRM already knows it. One is never
    # invented from a line typed on an enquiry form.
    company = (form.get('caller_company') or '').strip()
    org = (Organisation.query.filter(
        db.func.lower(Organisation.name) == company.lower()).first()
        if company else None)

    contact = Contact(first_name=first or 'Unknown', last_name=last or '.',
                      email=email, phone=phone, contact_type=kind,
                      organisation_id=org.id if org is not None else None)
    db.session.add(contact)
    db.session.flush()
    sync_type_to_role(contact)
    audit('create', entity='Contact', entity_id=contact.id,
          detail=f'from an enquiry{" as a " + kind if kind else ""}')
    return contact


def _lettable_projects():
    """The instructions a letting enquiry can be filed against, newest first."""
    return (Project.query.order_by(Project.id.desc()).all())


def _letting_instruction(form):
    """The instruction a landlord's enquiry is about.

    A landlord with space to let is not describing a property in free text —
    they are describing an instruction, either one already on the books or one
    that is about to be. The enquiry is linked to it, so the property, the
    client and the enquiry are the same record rather than three spellings of
    it. Returns the Project, or None where no choice was made.
    """
    mode = (form.get('letting_mode') or '').strip()
    if mode == 'existing':
        pid = _fint(form.get('project_id'))
        return Project.query.get(pid) if pid else None
    if mode != 'new':
        return None

    address = (form.get('new_address') or '').strip()
    if not address:
        return None            # nothing to make one from; nothing is invented

    # Reuses a property already on file at the same address rather than
    # putting a second copy of it on the register.
    prop = _find_or_create_property({
        'address': address,
        'postcode': form.get('new_postcode') or '',
        'property_type': form.get('new_property_type') or '',
        'size': form.get('new_size') or '',
    })
    project = Project(
        property_id=prop.id,
        name=f'To Let — {prop.address}',
        status='Active',
        instruction_type=INSTRUCTION_TO_LET,
        fee_earner_id=_fid(form.get('fee_earner_id')),
        # Whoever rang in is the landlord, as far as anything is known yet.
        landlord_name=_ftext(form.get('caller_name')),
        client=_ftext(form.get('caller_company')) or _ftext(form.get('caller_name')),
        client_phone=_ftext(form.get('caller_phone')),
        client_email=_ftext(form.get('caller_email')),
    )
    db.session.add(project)
    db.session.flush()
    audit('create', entity='Project', entity_id=project.id,
          detail='from a letting enquiry')
    return project


def _attach_letting_instruction(e, form):
    """Link the enquiry to its instruction, and name it after the property."""
    project = _letting_instruction(form)
    if project is None:
        return
    e.project_id = project.id
    e.property_id = project.property_id
    # The subject is built from the type and the property, and the property is
    # only known once the instruction is.
    e.subject = enquiry_subject(
        e.enquiry_type,
        Property.query.get(e.property_id) if e.property_id else None)


@app.route('/enquiries/new', methods=['GET', 'POST'])
@requires('create')
def enquiry_new():
    if request.method == 'POST':
        e = Enquiry(**_parse_enquiry_form(request.form))
        # The contact first: the enquiry is filed against whoever it is from,
        # and a new one takes the type the enquiry has already established.
        contact = _enquiry_contact(request.form, e.enquiry_type)
        if contact is not None:
            e.contact_id = contact.id
            if contact.organisation_id and not e.organisation_id:
                e.organisation_id = contact.organisation_id
        _attach_letting_instruction(e, request.form)
        db.session.add(e)
        db.session.flush()
        # Whatever the property can tell us that the form did not. Taken over
        # the telephone there is rarely time to ask for a budget and a type,
        # and the property being asked about answers both. Blanks only, so
        # anything that WAS asked for stands.
        kind = SIDES.get(enquiry_type_key(e.enquiry_type), (None, None))[1]
        filled, why = ([], {})
        if kind in LOOKING_FOR:
            filled, why = apply_profile_from_property(
                e, e.linked_property, e.linked_project)
        db.session.commit()
        note = profile_note(e.linked_property, filled, why)
        if note:
            audit('edit', entity='Enquiry', entity_id=e.id, detail=note)
            flash('Enquiry recorded. ' + note, 'success')
        else:
            flash('Enquiry recorded.', 'success')
        return redirect(url_for('enquiry_detail', id=e.id))
    return render_template('crm/enquiry_form.html', enquiry=None,
                           projects=_lettable_projects(),
                           contacts=_enquiry_contacts())


def _enquiry_activity(e):
    """Everything that has happened on an enquiry, newest first.

    Three sources are woven together: notes and correspondence, movements
    through the pipeline, and any diary appointments booked against it.
    """
    items = []

    for n in e.notes_chain:
        kind = {'inbound': 'Email in', 'outbound': 'Email out'}.get(n.direction, 'Note')
        items.append({
            'when': n.created_at, 'on': n.created_at.date() if n.created_at else None,
            'kind': kind, 'icon': '✉' if n.direction in ('inbound', 'outbound') else '✎',
            'title': n.subject or kind, 'body': n.body,
            'who': n.author, 'url': None, 'delete': url_for('enquiry_note_delete', id=n.id),
        })

    for ev in e.stage_events:
        items.append({
            'when': datetime.combine(ev.occurred_on or date.today(), datetime.min.time()),
            'on': ev.occurred_on, 'kind': 'Status', 'icon': '●',
            'title': ev.stage + (f' (from {ev.from_stage})' if ev.from_stage else ''),
            'body': ev.note, 'who': ev.author, 'url': None, 'delete': None,
        })

    for ap in DiaryEvent.query.filter_by(enquiry_id=e.id).all():
        label = EVENT_TYPES.get(ap.event_type, ('Appointment', ''))[0]
        items.append({
            'when': ap.start_at, 'on': ap.start_at.date() if ap.start_at else None,
            'kind': label, 'icon': '\U0001f4c5', 'title': ap.title,
            'body': ap.place or ap.notes, 'who': ap.owner,
            'url': url_for('diary_event', id=ap.id), 'delete': None,
        })

    items.sort(key=lambda i: i['when'] or datetime.min, reverse=True)
    return items


@app.route('/enquiries/<int:id>')
def enquiry_detail(id):
    e = Enquiry.query.get_or_404(id)
    # Properties answering what this enquiry asked for.
    #
    # Scored by score_requirement, the same function the applicant's own
    # matched properties and a property's matched applicants use. It had its
    # own scoring here, which drifted: it compared a budget to an asking rent
    # without putting the two on the same basis, so a £2,200 pcm shop read as
    # far too cheap for a £20,000–£30,000 pa budget; it never checked the
    # property type; and it counted a partial fit as a match where the shared
    # rule requires every requirement actually set to be met.
    #
    # One matcher, so the enquiry and the applicant it becomes cannot offer
    # different properties for the same requirements.
    matched = []
    for p in Property.query.filter_by(website_listed=True).all():
        score, _why = score_requirement(e, p)
        if score > 0:
            matched.append((score, p))
    matched.sort(key=lambda x: (-x[0], x[1].address or ''))
    matched_props = [p for _, p in matched[:6]]
    return render_template('crm/enquiry_detail.html', e=e, matched_props=matched_props,
                           today=date.today(),
                           activity=_enquiry_activity(e),
                           enquiry_stages=ENQUIRY_STAGES,
                           enquiry_stages_closed=ENQUIRY_STAGES_CLOSED,
                           next_stage=next_enquiry_stage(e.stage),
                           bucket=enquiry_bucket(e),
                           event_types=EVENT_TYPES,
                           all_contacts=Contact.query.order_by(Contact.last_name).all(),
                           all_properties=Property.query.order_by(Property.address).all(),
                           all_organisations=Organisation.query.order_by(Organisation.name).all(),
                           all_projects=Project.query.order_by(Project.name).all(),
                           unit_choices=unit_choices() if e.unit_unmatched else [])


@app.route('/enquiries/<int:id>/edit', methods=['GET', 'POST'])
@requires('edit')
def enquiry_edit(id):
    e = Enquiry.query.get_or_404(id)
    if request.method == 'POST':
        _save_enquiry_from_form(e, request.form)
        contact = _enquiry_contact(request.form, e.enquiry_type)
        if contact is not None:
            e.contact_id = contact.id
            if contact.organisation_id and not e.organisation_id:
                e.organisation_id = contact.organisation_id
        _attach_letting_instruction(e, request.form)
        db.session.commit()
        audit('edit', entity='Enquiry', entity_id=e.id)
        flash('Enquiry updated.', 'success')
        return _back_to('enquiry_detail', id=e.id)
    return render_template('crm/enquiry_form.html', enquiry=e,
                           projects=_lettable_projects(),
                           contacts=_enquiry_contacts())


def unit_choices():
    """Every unit an enquiry can be assigned to: instructions with a listing.

    Ordered by reference, which is how the office refers to them.
    """
    units = (Project.query.join(Listing, Listing.project_id == Project.id)
             .distinct().all())
    return sorted(units, key=lambda p: ((p.project_ref or '~'), p.name or ''))


@app.route('/enquiries/<int:id>/assign-unit', methods=['POST'])
@requires('edit')
def enquiry_assign_unit(id):
    """Link an enquiry to the unit it is about, by hand.

    For the enquiries the reference could not place. The unit's instruction
    carries its property, so the property follows the unit and the two can
    never disagree.
    """
    e = Enquiry.query.get_or_404(id)
    raw = (request.form.get('project_id') or '').strip()
    proj = Project.query.get(int(raw)) if raw.isdigit() else None
    if proj is None:
        flash('Choose the unit this enquiry is about.', 'error')
        return redirect(url_for('enquiry_detail', id=e.id))
    e.project_id = proj.id
    if proj.property_id:
        e.property_id = proj.property_id
    db.session.commit()
    audit('edit', entity='Enquiry', entity_id=e.id,
          detail=f'unit assigned: {proj.project_ref or proj.name}')
    flash(f'Enquiry linked to {proj.project_ref or proj.name}.', 'success')
    return redirect(url_for('enquiry_detail', id=e.id))


@app.route('/enquiries/<int:id>/log-contact', methods=['POST'])
@requires('edit')
def enquiry_log_contact(id):
    e = Enquiry.query.get_or_404(id)
    e.last_contact_date = date.today()
    nf = request.form.get('next_follow_up', '').strip()
    if nf:
        try: e.next_follow_up = datetime.strptime(nf, '%Y-%m-%d').date()
        except: pass
    db.session.commit()
    flash(f'Contact logged for "{e.subject}". Follow-up set.', 'success')
    return redirect(request.referrer or url_for('enquiries_list'))


@app.route('/enquiries/<int:id>/register-applicant', methods=['POST'])
@requires('edit')
def enquiry_register_applicant(id):
    """Register the enquirer as an applicant on the instruction they asked about.

    Everything the enquiry established is carried onto the person — the
    budget range, the property type, the area, the size — because the matcher
    reads the applicant and not the enquiry. Nothing already on them is
    overwritten, and everything carried over stays editable on their own
    requirements box afterwards.
    """
    e = Enquiry.query.get_or_404(id)
    contact = e.contact
    if contact is None:
        flash('There is nobody on this enquiry to register. Link a contact first.',
              'error')
        return redirect(url_for('enquiry_detail', id=id))

    # A landlord or a seller asking about their own property is not looking
    # for one. Registering them would have them chased as an applicant.
    kind = (contact.contact_type or '').strip()
    if kind and kind not in LOOKING_FOR:
        flash(f'{contact.full_name} is recorded as a {kind}, so they are not '
              'an applicant. Change their type first if that is wrong.', 'error')
        return redirect(url_for('enquiry_detail', id=id))

    if not kind:
        # The enquiry has already established which side of the market they
        # are on; this is the same rule the enquiry form uses.
        settled = SIDES.get(enquiry_type_key(e.enquiry_type), (None, None))[1]
        if settled in LOOKING_FOR:
            contact.contact_type = settled
            sync_type_to_role(contact)

    row, written, reasons = register_applicant_from_enquiry(e, contact)
    db.session.commit()

    note = profile_note(e.linked_property, written, reasons)
    audit('edit', entity='Contact', entity_id=contact.id,
          detail=f'registered as an applicant from enquiry {e.id}'
                 + (f'; {note}' if note else ''))

    where = e.linked_project.name if e.linked_project is not None else None
    said = [f'{contact.full_name} is registered as an applicant']
    if where:
        said.append(f'on {where}')
    flash(' '.join(said) + '.'
          + (' ' + note if note else '')
          + ' Everything filled in can be changed on their record.', 'success')
    return redirect(url_for('enquiry_detail', id=id))


@app.route('/enquiries/<int:id>/archive', methods=['POST'])
@requires('edit')
def enquiry_archive(id):
    """Put an enquiry away, or bring it back. Nothing is deleted."""
    e = Enquiry.query.get_or_404(id)
    e.archived = not bool(e.archived)
    db.session.commit()
    audit('archive' if e.archived else 'restore', entity='Enquiry', entity_id=e.id)
    flash('Enquiry archived.' if e.archived else 'Enquiry restored.', 'info')
    return _back_to('enquiry_detail', id=e.id)


@app.route('/enquiries/<int:id>/schedule', methods=['POST'])
def enquiry_schedule(id):
    """Book a call, viewing or task against an enquiry, in the CRM diary.

    Appointments are held at a property, so the enquiry's property is used;
    without one there is nowhere to put the appointment.
    """
    e = Enquiry.query.get_or_404(id)
    if not e.property_id:
        flash('Link a property to this enquiry before booking anything in the diary.', 'warning')
        return redirect(url_for('enquiry_detail', id=e.id))

    kind = request.form.get('event_type', 'appointment')
    if kind not in EVENT_TYPES:
        kind = 'appointment'
    try:
        local = datetime.strptime(request.form.get('start', ''), '%Y-%m-%dT%H:%M')
    except ValueError:
        flash('Choose a date and time.', 'warning')
        return redirect(url_for('enquiry_detail', id=e.id))
    minutes = _fint(request.form.get('minutes')) or 60
    start = from_london(local)          # the diary stores UTC, shows London

    prop = Property.query.get(e.property_id)
    ev = DiaryEvent(
        title=request.form.get('title', '').strip()
              or f'{EVENT_TYPES[kind][0]} — {e.subject[:80]}',
        start_at=start, end_at=start + timedelta(minutes=minutes),
        event_type=kind,
        owner=request.form.get('owner', '').strip() or e.fee_earner
              or getattr(current_user, 'username', None),
        property_id=e.property_id, contact_id=e.contact_id,
        project_id=e.project_id, enquiry_id=e.id,
        location=property_address(prop),
        notes=request.form.get('notes', '').strip() or None,
        created_by=getattr(current_user, 'username', None),
    )
    db.session.add(ev)
    if kind == 'call':
        e.next_call_date = local.date()
    db.session.commit()
    audit('create', entity='DiaryEvent', entity_id=ev.id, detail=f'from enquiry {e.id}')
    flash(f'{EVENT_TYPES[kind][0]} added to the diary.', 'success')
    return redirect(url_for('enquiry_detail', id=e.id))


@app.route('/enquiries/<int:id>/delete', methods=['POST'])
@requires('delete')
def enquiry_delete(id):
    e = Enquiry.query.get_or_404(id)
    db.session.delete(e)
    db.session.commit()
    flash('Enquiry deleted.', 'info')
    return redirect(url_for('enquiries_list'))


@app.route('/enquiries/<int:id>/notes/add', methods=['POST'])
def enquiry_note_add(id):
    e = Enquiry.query.get_or_404(id)
    body = request.form.get('body', '').strip()
    if body:
        n = EnquiryNote(
            enquiry_id=id,
            direction=request.form.get('direction', 'note'),
            subject=request.form.get('subject', '').strip() or None,
            body=body,
            author=request.form.get('author', '').strip() or 'Unknown',
        )
        db.session.add(n)
        e.last_contact_date = date.today()
        lf = request.form.get('next_follow_up', '').strip()
        if lf:
            try: e.next_follow_up = datetime.strptime(lf, '%Y-%m-%d').date()
            except: pass
        db.session.commit()
        flash('Note added.', 'success')
    return redirect(url_for('enquiry_detail', id=id))


@app.route('/enquiry-notes/<int:id>/delete', methods=['POST'])
@requires('delete')
def enquiry_note_delete(id):
    n = EnquiryNote.query.get_or_404(id)
    enq_id = n.enquiry_id
    db.session.delete(n)
    db.session.commit()
    return redirect(url_for('enquiry_detail', id=enq_id))


# ── Email Integration ──────────────────────────────────────────────────────────

@app.route('/email/sync', methods=['POST'])
@requires('admin')
@requires('admin')
def email_sync_trigger():
    from email_sync import sync_inbox, check_configured
    if not check_configured():
        flash('Email not configured — set MS_TENANT_ID, MS_CLIENT_ID, MS_CLIENT_SECRET in Railway variables.', 'warning')
        return redirect(request.referrer or url_for('dashboard'))
    try:
        counts = sync_inbox(db, Contact, Enquiry, EnquiryNote)
        leads, emails = counts['leads'], counts['emails']
        if leads and emails:
            msg = f'Synced {emails} new email(s) and {leads} portal lead(s).'
        elif leads:
            msg = f'Synced {leads} new portal lead(s).'
        elif emails:
            msg = f'Synced {emails} new email(s).'
        else:
            msg = 'No new emails.'
        flash(msg, 'success' if (leads or emails) else 'info')
    except Exception as ex:
        flash(f'Email sync failed: {ex}', 'danger')
    return redirect(request.referrer or url_for('enquiries_list'))


@app.route('/enquiries/<int:id>/send-email', methods=['POST'])
def enquiry_send_email(id):
    from email_sync import send_email, check_configured
    if not check_configured():
        flash('Email not configured — set MS variables in Railway.', 'warning')
        return redirect(url_for('enquiry_detail', id=id))
    e       = Enquiry.query.get_or_404(id)
    to_addr = request.form.get('to_address', '').strip()
    subject = request.form.get('subject', '').strip()
    body    = request.form.get('body', '').strip()
    author  = request.form.get('author', 'BC').strip() or 'BC'
    if not all([to_addr, subject, body]):
        flash('Please fill in all fields.', 'warning')
        return redirect(url_for('enquiry_detail', id=id))
    try:
        send_email(to_addr, subject, f"<p>{'<br>'.join(body.splitlines())}</p>")
        db.session.add(EnquiryNote(
            enquiry_id=id, direction='outbound',
            subject=subject, body=body, author=author,
        ))
        e.last_contact_date = date.today()
        nf = request.form.get('next_follow_up', '').strip()
        if nf:
            try: e.next_follow_up = datetime.strptime(nf, '%Y-%m-%d').date()
            except: pass
        db.session.commit()
        flash(f'Email sent to {to_addr}.', 'success')
    except Exception as ex:
        flash(f'Failed to send email: {ex}', 'danger')
    return redirect(url_for('enquiry_detail', id=id))


# ── Property-Contact Matching & Auto-linking ──────────────────────────────────

# ── What a property tells us about the person enquiring about it ────────────
import applicant_profile as apro


def advertised_figure(prop, project=None):
    """The figure the property is actually advertised at, and its basis.

    The listing is the advert, so it is asked first: it is what the website
    and the portals show and what somebody enquiring has just read. The
    property's own fields are the fallback, for a property on the books
    without a live listing.

    Returns (amount, unit), either of which may be None.
    """
    listing = None
    if project is not None and getattr(project, 'project_listings', None):
        listing = project.project_listings[0]
    elif prop is not None:
        # A property reached without its instruction: take its newest listing.
        listing = (Listing.query.filter_by(property_id=prop.id)
                   .order_by(Listing.id.desc()).first())

    for source in (listing, prop):
        if source is None:
            continue
        amount = getattr(source, 'listing_price', None)
        unit = getattr(source, 'listing_price_unit', None)
        if amount and unit:
            return amount, unit
    return None, None


def derive_applicant_profile(prop, project=None):
    """The requirements implied by the property an enquiry is about.

    Nothing is written here — the caller decides what to do with it, and
    every caller fills blanks only. Returns (fields, reasons); see
    applicant_profile.profile_from_property.
    """
    if prop is None:
        return {}, {}
    amount, unit = advertised_figure(prop, project)
    return apro.profile_from_property(
        property_type=getattr(prop, 'property_type', None),
        use_class=getattr(prop, 'use_class', None),
        category=getattr(prop, 'website_category', None),
        area=getattr(prop, 'area', None),
        price=amount, price_unit=unit)


def apply_profile_from_property(record, prop, project=None):
    """Fill a record's blank requirement fields from the property.

    Used on an enquiry as it is taken, and on an applicant as they are
    registered. Only ever fills a blank: a figure somebody has typed, or one
    carried over from an earlier enquiry, is left alone.

    Returns (written, reasons) — the field names actually filled, and where
    they came from, so the record can say so.
    """
    fields, reasons = derive_applicant_profile(prop, project)
    if not fields:
        return [], {}
    written = apro.fill_blanks(record, fields)
    return written, reasons


def profile_note(prop, written, reasons):
    """One line for the audit log and the activity trail, in plain words."""
    if not written:
        return None
    # The budget is three fields and one decision, so it is said once.
    money = [f for f in written if f.startswith('req_budget')]
    parts = []
    if money:
        parts.append(reasons.get('req_budget', 'a budget range'))
    for name in written:
        if name in ('req_budget_min', 'req_budget_max', 'req_budget_unit'):
            continue
        if name in reasons:
            parts.append(reasons[name])
    where = getattr(prop, 'address', None) or 'the property enquired about'
    return f'Filled in from {where}: ' + '; '.join(parts) + '.'


# Which requirement fields move from an enquiry onto the applicant. The
# enquiry is where the conversation was recorded, so it is the better source
# than the property: anything the office corrected on the enquiry is carried
# over as corrected, not re-derived from the advert.
CARRIED_TO_APPLICANT = (
    'req_category', 'req_property_type', 'req_use_class', 'req_area',
    'req_size_min', 'req_size_max',
    'req_budget_min', 'req_budget_max', 'req_budget_unit',
    'req_tenure', 'req_notes',
)


def register_applicant_from_enquiry(enq, contact=None):
    """Turn an enquiry into a registered applicant.

    Three things happen, and all three only ever fill a blank:

      1. The requirements recorded on the enquiry are carried onto the person,
         because the matcher reads the person and not the enquiry.
      2. Anything the enquiry never established is worked out from the
         property it is about, so an enquiry taken in a hurry still leaves a
         usable profile.
      3. They are put on the instruction's applicant register, with the
         property reference in the note so it reads plainly on the list.

    Nothing already on the applicant is overwritten. Somebody who has told us
    they want 2,000 sq ft in Chelsea keeps that, whatever they happened to
    ring about today.

    Returns (applicant_row, written, reasons).
    """
    contact = contact or enq.contact
    if contact is None:
        return None, [], {}

    prop = enq.linked_property
    project = enq.linked_project

    # 1. The enquiry's own answers.
    from_enquiry = {name: getattr(enq, name, None) for name in CARRIED_TO_APPLICANT}
    written = apro.fill_blanks(contact, from_enquiry)
    reasons = {name: 'recorded on the enquiry' for name in written}

    # 2. Then the property, for whatever is still blank.
    if prop is not None:
        more, why = apply_profile_from_property(contact, prop, project)
        written += more
        reasons.update({k: v for k, v in why.items()
                        if k in more or k == 'req_budget'})

    # A requirement is only ever matched for the side of the market they are
    # on, and the budget basis is what says which. Without it the matcher
    # cannot tell a letting from a sale.
    if not contact.req_budget_unit and contact.req_budget_max:
        amount, unit = advertised_figure(prop, project)
        if unit:
            contact.req_budget_unit = unit
            written.append('req_budget_unit')

    # 3. The register. The reference goes in the note so the applicant list
    #    says which instruction brought them in without another lookup.
    row = None
    if project is not None:
        row = ProjectApplicant.query.filter_by(
            project_id=project.id, contact_id=contact.id).first()
        if row is None:
            ref = project.project_ref or (prop.address if prop is not None else None)
            row = ProjectApplicant(
                project_id=project.id, contact_id=contact.id,
                status='Active Applicant', auto_linked=False,
                notes=f'Registered from enquiry'
                      + (f' on {ref}' if ref else ''))
            db.session.add(row)

    return row, written, reasons


def auto_link_contact_to_projects(contact):
    """When a contact enquires, auto-register them on any matching active project."""
    if not contact.req_category:
        return []
    linked = []
    active_projects = Project.query.filter_by(status='Active').all()
    for project in active_projects:
        if not project.property:
            continue
        matches = match_contacts_to_property(project.property)
        for score, reasons, c in matches:
            if c.id == contact.id and score >= 3:
                # Check not already linked
                existing = ProjectApplicant.query.filter_by(
                    project_id=project.id, contact_id=contact.id).first()
                if not existing:
                    pa = ProjectApplicant(
                        project_id=project.id,
                        contact_id=contact.id,
                        status='Active Applicant',
                        match_score=score,
                        auto_linked=True,
                        notes=', '.join(reasons),
                    )
                    db.session.add(pa)
                    linked.append(project)
    if linked:
        db.session.commit()
    return linked


def property_on_the_market(prop):
    """How a property is on the market right now, or None if it is not.

    Returns the instruction type of the live instruction behind it. Only
    For Sale – Available and To Let – Available count: a market appraisal, a
    prospect or an archived instruction is not something to offer an
    applicant, whatever the building itself looks like.
    """
    if prop is None:
        return None
    for pj in prop.projects:
        if pj.status != 'Active':
            continue
        if pj.instruction_type not in (INSTRUCTION_FOR_SALE, INSTRUCTION_TO_LET):
            continue
        # Where the instruction has a website listing, that listing must still
        # be available — a let-agreed or sold unit is off the market.
        listings = list(pj.project_listings)
        if listings and not any(l.is_available for l in listings):
            continue
        return pj.instruction_type
    return None


# Months in a year, for putting a monthly rent and an annual one on the same
# footing. A quoted pcm figure is a twelfth of the year's rent, not a calendar
# month's worth of some other sum, so this is exact rather than an estimate.
MONTHS_IN_YEAR = 12


def annual_equivalent(amount, unit):
    """A rent as a yearly figure, whatever basis it was quoted on.

    A sale price is returned as it stands: it is a capital figure and
    multiplying it by twelve would be nonsense. A unit nobody has recorded is
    taken as annual, which is how the office quotes commercial rent by
    default.
    """
    if amount in (None, ''):
        return None
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return None
    if (unit or '').strip().lower() == 'pcm':
        return amount * MONTHS_IN_YEAR
    return amount


def score_requirement(c, prop):
    """How well one property answers one applicant's requirements.

    Returns (score, reasons), and (0, []) unless the property satisfies every
    requirement the applicant has actually set. A requirement the applicant
    has left blank is not checked; one they have set must be met, and a
    property with nothing recorded for that criterion cannot meet it.

    Both directions of matching use this, so an applicant's matched properties
    and a property's matched applicants can never disagree.
    """
    if c is None or prop is None:
        return 0, []

    # ── On the market at all? ──
    available_as = property_on_the_market(prop)
    if available_as is None:
        return 0, []
    reasons = [available_as]
    score = 2

    # ── To let or for sale, as the applicant's budget basis says ──
    if c.req_budget_unit:
        wanted = INSTRUCTION_FOR_SALE if c.req_budget_unit == 'sale' else INSTRUCTION_TO_LET
        if available_as != wanted:
            return 0, []

    def unmet(applicant_value, property_value):
        """A requirement is unmet if it is set and the property cannot meet it."""
        return bool(applicant_value) and not property_value

    # ── Category ──
    if c.req_category:
        if unmet(c.req_category, prop.website_category) or \
                c.req_category.lower() != (prop.website_category or '').lower():
            return 0, []
        score += 3; reasons.append('Category match')

    # ── Use class ──
    if c.req_use_class:
        if unmet(c.req_use_class, prop.use_class) or \
                c.req_use_class.lower() != (prop.use_class or '').lower():
            return 0, []
        score += 2; reasons.append('Use class match')

    # ── Property type ──
    if c.req_property_type:
        # Whole-value, so Industrial never answers a request for Light
        # Industrial, and neither answers a request for a Creative studio.
        if not same_property_type(c.req_property_type, prop.property_type):
            return 0, []
        score += 2; reasons.append('Type match')

    # ── Area ──
    if c.req_area:
        wanted = [a.strip().lower() for a in c.req_area.split(',') if a.strip()]
        where = f"{prop.area or ''} {prop.postcode or ''}".lower()
        hit = next((a for a in wanted if a in where), None)
        if not hit:
            return 0, []
        score += 2; reasons.append(f'Area match ({hit.title()})')

    # ── Size, as a range ──
    if c.req_size_min or c.req_size_max:
        if not prop.size:
            return 0, []
        if c.req_size_min and prop.size < c.req_size_min:
            return 0, []
        if c.req_size_max and prop.size > c.req_size_max:
            return 0, []
        score += 2; reasons.append('Size in range')

    # ── Budget, as a range ──
    #
    # Both sides are put on the same basis before they are compared. An
    # applicant's budget may be monthly and a property's rent annual —
    # commercial space is advertised both ways — and comparing the two
    # figures as they stand is meaningless: £2,200 pcm read against a
    # £20,000–£30,000 pa budget looks far too cheap and the property is
    # dropped, when £26,400 a year is squarely inside it.
    #
    # A sale price is left alone. It is not a rent and does not annualise;
    # the check above has already made sure a sale budget only ever meets a
    # for-sale property.
    if c.req_budget_min or c.req_budget_max:
        if not prop.listing_price:
            return 0, []
        asking = annual_equivalent(prop.listing_price, prop.listing_price_unit)
        low = annual_equivalent(c.req_budget_min, c.req_budget_unit)
        high = annual_equivalent(c.req_budget_max, c.req_budget_unit)
        if asking is None:
            return 0, []
        if low is not None and asking < low:
            return 0, []
        if high is not None and asking > high:
            return 0, []
        score += 3; reasons.append('Within budget')

    return score, reasons


def match_contacts_to_property(prop):
    """Return [(score, reasons, contact)] best first, for a property."""
    if not prop:
        return []
    results = []
    for c in Contact.query.filter(Contact.req_category != None).all():
        score, reasons = score_requirement(c, prop)
        if score > 0:
            results.append((score, reasons, c))
    return sorted(results, key=lambda x: x[0], reverse=True)


def match_properties_to_contact(contact, limit=12):
    """Properties answering an applicant's requirements, best first.

    Read live from the property register, so the list follows whatever is
    currently saved against the applicant — change a requirement and this
    changes with it.
    """
    if contact is None:
        return []
    if not any([contact.req_category, contact.req_use_class, contact.req_property_type,
                contact.req_area, contact.req_size_min, contact.req_size_max,
                contact.req_budget_min, contact.req_budget_max]):
        return []                       # nothing asked for, so nothing to match
    results = []
    for prop in Property.query.all():
        score, reasons = score_requirement(contact, prop)
        if score > 0:
            results.append({'score': score, 'reasons': reasons, 'prop': prop})
    results.sort(key=lambda r: (-r['score'], r['prop'].address or ''))
    return results[:limit]


# ── Project Tasks ─────────────────────────────────────────────────────────────

# ── Property particulars ─────────────────────────────────────────────────────

def has_letting_terms(listing):
    """Whether a rent has actually been put on this listing."""
    if not listing or not listing.set_as_to_let:
        return False
    if listing.rent_on_application:
        return True
    if listing.listing_price_unit == 'sale':
        return False
    return bool(listing.listing_price or clean_strapline(listing.price_display))


def has_sale_terms(listing):
    """Whether a sale price has actually been put on this listing."""
    if not listing or not listing.set_as_for_sale:
        return False
    if listing.sale_price or clean_strapline(listing.sale_price_display):
        return True
    return listing.listing_price_unit == 'sale' and bool(
        listing.listing_price or clean_strapline(listing.price_display))


def marketing_instruction(project, listing=None):
    """How the property is being marketed: FOR SALE, TO LET, or both.

    Read from what is saved — the instruction type, and the listing's own
    for-sale and to-let switches — never from the words in the strapline. A
    brochure that inferred "to let" from a strapline would put the wrong thing
    on a sale.

    Returns None for an instruction that is not being marketed at all, such as
    a market appraisal, so nothing is claimed on its behalf.
    """
    kind = (project.instruction_type or '') if project else ''
    if kind == INSTRUCTION_FOR_SALE:
        # The instruction settles it. A property is only also advertised the
        # other way where a figure has actually been entered for it — the
        # to-let switch is on by default on every listing, so on its own it
        # would put TO LET on the cover of every sale.
        for_sale, to_let = True, has_letting_terms(listing)
    elif kind == INSTRUCTION_TO_LET:
        for_sale, to_let = has_sale_terms(listing), True
    else:
        for_sale = bool(listing and listing.set_as_for_sale and has_sale_terms(listing))
        to_let = bool(listing and listing.set_as_to_let and has_letting_terms(listing))
        if not (for_sale or to_let):
            return None
    if for_sale and to_let:
        return 'FOR SALE | TO LET'
    if for_sale:
        return 'FOR SALE'
    if to_let:
        return 'TO LET'
    return None


def cover_wording(strapline, instruction):
    """The line as it will appear on the brochure cover.

    A strapline that already says FOR SALE or TO LET is used exactly as it was
    written — the wording is never added twice. One that does not carries the
    instruction inserted for the brochure only; the saved strapline is left
    alone, so what was typed is what stays on the record.
    """
    line = clean_strapline(strapline)
    if not instruction:
        return line
    already = line.upper()
    wanted = [w.strip() for w in instruction.split('|')]
    if all(w in already for w in wanted):
        return line                       # it says it already
    if not line:
        return instruction
    # Any part it does say is not repeated, so FOR SALE | TO LET on a strapline
    # that already says TO LET adds only FOR SALE.
    missing = ' | '.join(w for w in wanted if w not in already)
    if not missing:
        return line
    parts = [p.strip() for p in line.split('|') if p.strip()]
    if len(parts) >= 2:
        return ' | '.join([parts[0], missing] + parts[1:])
    return f'{line} | {missing}'


# ── Key terms ───────────────────────────────────────────────────────────────
# One field, one list, used by the particulars, the website and the portals.
# It is stored as text with one term to a line, so nothing had to be migrated
# and an older single-line entry still reads correctly.

KEY_TERMS_MAX = 6          # how many a set of particulars will print

# Separators somebody might actually use. A hyphen is only treated as a bullet
# at the start of a line, never inside a term, or "Self-contained" would break
# in half.
_TERM_BULLET = re.compile(r'^[\s]*[\u2022\u00b7\u25aa\u25cf\u2023\u2043*\-\u2013\u2014]+\s*')
_TERM_NUMBER = re.compile(r'^[\s]*\d{1,2}[.)]\s+')
_TERM_SPLIT = re.compile(r'[\n\r\u2022\u00b7\u25aa\u25cf\u2023\u2043|;]+')


def key_terms_list(value, limit=None):
    """The saved key terms as separate entries, in the order they were entered.

    Wording, capitalisation and order are preserved exactly. Nothing is
    rewritten, summarised or combined, and nothing is invented: this only
    splits what was typed and tidies the bullet somebody pasted in front of it.

    Duplicates are dropped, comparing case-insensitively but keeping the first
    spelling, so the same term cannot appear twice on a brochure.
    """
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = _TERM_SPLIT.split(str(value))
    out, seen = [], set()
    for item in raw:
        term = _TERM_NUMBER.sub('', _TERM_BULLET.sub('', str(item))).strip()
        term = re.sub(r'\s+', ' ', term).strip(' .;,\u00b7')
        if not term:
            continue
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
        if limit and len(out) >= limit:
            break
    return out


def key_terms_text(terms):
    """A list of terms back to how the field stores them: one to a line."""
    return '\n'.join(key_terms_list(terms))


app.jinja_env.globals['key_terms_list'] = key_terms_list
app.jinja_env.globals['KEY_TERMS_MAX'] = KEY_TERMS_MAX


def clean_strapline(value):
    """A strapline as it will be used: one line, spacing tidied, nothing else.

    The wording, the capitals and the vertical bars are left exactly as they
    were typed. This only collapses stray whitespace and newlines, which would
    otherwise break a single-line field.
    """
    return ' '.join(str(value or '').split())


# ── Business rates ──────────────────────────────────────────────────────────
# The arithmetic is in business_rates.py, which knows nothing about the CRM.
# What follows is the part that does: which councils exist, which multipliers
# are on record, and the exact words that go on a set of particulars.

import business_rates as br

app.jinja_env.globals['br'] = br
app.jinja_env.globals['RELIEF_TYPES'] = br.RELIEF_TYPES
app.jinja_env.globals['MULTIPLIER_TYPES'] = br.MULTIPLIER_TYPES


# The councils the office deals with today. Seeded once; from then on they are
# edited in the CRM, so correcting a telephone number is not a code change.
# Anything added here later appears everywhere without a change to the
# property table or to the particulars template.
COUNCIL_SEED = [
    {'name': 'London Borough of Hammersmith & Fulham',
     'short_name': 'Hammersmith & Fulham',
     'phone': '020 8753 6681',
     'website': 'https://www.lbhf.gov.uk/business/business-rates'},
    {'name': 'Royal Borough of Kensington and Chelsea',
     'short_name': 'Kensington and Chelsea',
     'phone': '020 7361 2828',
     'website': 'https://www.rbkc.gov.uk/business/business-rates'},
    # Taken from the council's own contact page on 10 September 2026. Left
    # unverified like the rest until somebody in the office has rung it.
    {'name': 'Wandsworth Borough Council',
     'short_name': 'Wandsworth',
     'phone': '020 8871 6454',
     'email': 'brates@wandsworth.gov.uk',
     'address': ('Business Rates Service, PO Box 65993, Town Hall, '
                 'Wandsworth High Street, London SW18 9LB'),
     'website': 'https://www.wandsworth.gov.uk/business-and-licensing/business-rates/'},
]


# England's published multipliers. Seeded so the calculator works out of the
# box, and left UNVERIFIED on purpose: `verified_on` stays empty until somebody
# in the office has checked the figure against gov.uk and said so. The screen
# says plainly when a multiplier has not been verified.
#
# rv_min / rv_max are in pence and rv_max is exclusive, so the small business
# multiplier covers rateable values below £51,000.
#
# 2026/27 is the first year England has had FIVE multipliers rather than two.
# 1 April 2026 was a revaluation: a new rating list took effect, rateable
# values changed and the multipliers were rebased, which is why 55.5p became
# 48.0p. A 2025/26 bill and a 2026/27 bill must therefore never be compared on
# the same rateable value.
#
# The two retail, hospitality and leisure multipliers are set 5p below their
# national equivalents (48.0 − 5 = 43.0, 43.2 − 5 = 38.2) and the high-value
# multiplier 2.8p above the standard (48.0 + 2.8 = 50.8), which is the check
# that these are not transcription errors.
#
# There is NO reduced rate at £500,000 and above: the high-value multiplier
# overrides the RHL ones, so a shop with a rateable value of £500,000 pays
# 50.8p and not 43.0p. Hence the £500,000 ceiling on the three middle rows.
#
# The RHL rows carry a category, so they are never proposed on the CRM's own
# initiative — qualifying use is a fact the billing authority establishes and
# most councils make the ratepayer apply or self-certify. They stay in the list
# to be chosen by hand.
MULTIPLIER_SEED = [
    ('2023/24', 'Standard multiplier',       'Standard',       51200, 5_100_000, None),
    ('2023/24', 'Small business multiplier', 'Small business', 49900, None, 5_100_000),
    ('2024/25', 'Standard multiplier',       'Standard',       54600, 5_100_000, None),
    ('2024/25', 'Small business multiplier', 'Small business', 49900, None, 5_100_000),
    ('2025/26', 'Standard multiplier',       'Standard',       55500, 5_100_000, None),
    ('2025/26', 'Small business multiplier', 'Small business', 49900, None, 5_100_000),
    # 2026/27, from MHCLG business rates information letter 2/2026 (10 Feb 2026).
    ('2026/27', 'Small business multiplier', 'Small business', 43200, None, 5_100_000),
    ('2026/27', 'Standard multiplier',       'Standard',       48000, 5_100_000, 50_000_000),
    ('2026/27', 'High-value multiplier',     'Other',          50800, 50_000_000, None),
    ('2026/27', 'Small business retail, hospitality and leisure multiplier',
     'Small business', 38200, None, 5_100_000, 'Retail, Hospitality or Leisure'),
    ('2026/27', 'Standard retail, hospitality and leisure multiplier',
     'Standard',       43000, 5_100_000, 50_000_000, 'Retail, Hospitality or Leisure'),
]
MULTIPLIER_SOURCE = 'https://www.gov.uk/calculate-your-business-rates'

# Where a year's figures came from, where it is not the general page above.
MULTIPLIER_SOURCE_BY_YEAR = {
    '2026/27': ('https://www.gov.uk/government/publications/'
                '22026-notification-of-non-domestic-rating-multipliers-for-202627'),
}


def seed_rates_reference():
    """Put the councils and multipliers on record if they are not already.

    Idempotent and non-destructive: a row that already exists is left exactly
    as it is, so an office correction is never overwritten by a later deploy.
    """
    added = {'councils': 0, 'multipliers': 0}
    for row in COUNCIL_SEED:
        if not Council.query.filter_by(name=row['name']).first():
            db.session.add(Council(**row))
            added['councils'] += 1
    for row in MULTIPLIER_SEED:
        # A row may carry a category as a seventh field; most do not.
        tax_year, name, kind, value, rv_min, rv_max = row[:6]
        category = row[6] if len(row) > 6 else None
        # Still keyed on year and name, so a row already on record — including
        # one the office has corrected — is left exactly as it is. Adding
        # 2026/27 here therefore changes nothing for the years above.
        exists = RatesMultiplier.query.filter_by(tax_year=tax_year, name=name).first()
        if exists:
            continue
        starts, ends = br.tax_year_bounds(tax_year)
        db.session.add(RatesMultiplier(
            tax_year=tax_year, name=name, multiplier_type=kind, value=value,
            category=category, rv_min=rv_min, rv_max=rv_max,
            starts_on=starts, ends_on=ends,
            source=MULTIPLIER_SOURCE_BY_YEAR.get(tax_year, MULTIPLIER_SOURCE),
            verified_on=None))
        added['multipliers'] += 1
    if added['councils'] or added['multipliers']:
        db.session.commit()
        app.logger.info('Rates reference seeded: %s', added)
    return added


def councils(include=None):
    """Every council that may be chosen, plus one that is no longer active if
    a property still points at it — so an old record still reads correctly.

    `include` is a council id, and the comparison used to be `include not in
    rows` — an integer against a list of Council objects, which is never a
    match. So the council a property already pointed at was added a second
    time, and every property showed its own authority twice in the list. The
    ids are compared now.
    """
    rows = Council.query.filter_by(active=True).order_by(Council.name).all()
    if include is None:
        return rows
    wanted = include if isinstance(include, int) else getattr(include, 'id', None)
    if wanted is not None and not any(c.id == wanted for c in rows):
        kept = Council.query.get(wanted)
        if kept:
            rows = sorted(rows + [kept], key=lambda c: c.name)
    return rows


def multiplier_rows(tax_year):
    """The multipliers on record for a tax year, as plain dictionaries."""
    rows = (RatesMultiplier.query
            .filter_by(tax_year=tax_year, active=True)
            .order_by(RatesMultiplier.name).all())
    return [r.as_row() for r in rows]


def suggest_multiplier_for(tax_year, rateable_value_pence, property_type=None):
    """What the CRM would propose for this property, or nothing.

    A proposal, shown with its reasoning and always overridable. It uses the
    rateable value and the property type only — never anything about the
    occupier, which the CRM does not know and must not assume.
    """
    return br.suggest_multiplier(multiplier_rows(tax_year),
                                 rateable_value_pence, property_type)


# ── What goes on a brochure ─────────────────────────────────────────────────

def brochure_money(pence):
    """A rates figure as a brochure writes it: £14,561, not £14,561.00.

    The pennies are kept everywhere they matter — in the calculation, in the
    saved record and on the screens — and dropped only here, where a qualified
    estimate does not pretend to that precision.
    """
    from decimal import Decimal, ROUND_HALF_UP
    if pence is None:
        return None
    pounds = (Decimal(int(pence)) / 100).quantize(Decimal('1'),
                                                  rounding=ROUND_HALF_UP)
    return f'£{pounds:,}'


def rates_audience(instruction):
    """Who a rates note addresses, from how the property is being marketed.

    Sale particulars must not talk only to tenants.
    """
    if instruction and 'FOR SALE' in instruction and 'TO LET' in instruction:
        return 'Prospective purchasers and tenants'
    if instruction and 'FOR SALE' in instruction:
        return 'Prospective purchasers and occupiers'
    return 'Prospective tenants'


def council_the(name):
    """A council's name with its article, so a sentence reads properly.

    "the London Borough of Hammersmith & Fulham" is right; "the Hounslow
    Council" is not. Rather than write "the" into each sentence and get it
    wrong for the next council added, the article belongs to the name.
    """
    text = (name or '').strip()
    if not text:
        return text
    lower = text.lower()
    if lower.startswith('the '):
        return text
    for prefix in ('london borough', 'royal borough', 'borough of', 'city of',
                   'city and', 'council of', 'corporation of', 'county of',
                   'district of', 'isles of'):
        if lower.startswith(prefix):
            return f'the {text}'
    return text


def rates_paragraph(prop, instruction=None):
    """The business rates note, exactly as it will be printed.

    The figure is always the CRM's own estimate and is always called one. The
    brochure never suggests the council has supplied or confirmed it, because
    the council has not: this is the CRM's arithmetic on a rateable value.

    Three cases:
      - there is an estimate, so it is quoted and qualified;
      - the council is known but there is no estimate, so the reader is sent to
        the council rather than shown a made-up figure or a nought;
      - the council is not known either, so nothing is claimed and no council's
        details are printed.

    Internal calculation notes never appear here.
    """
    audience = rates_audience(instruction)
    council = prop.council if prop else None
    amount = prop.rates_for_brochure if prop else None

    if council and amount is not None:
        name = council_the(council.name)
        phone = (council.phone or '').strip()
        line = (f'The estimated rates payable for the current year are '
                f'{brochure_money(amount)}, subject to the occupier’s circumstances '
                f'and any applicable reliefs or adjustments. {audience} are '
                f'advised to confirm this information with {name}')
        return f'{line} by telephoning {phone}.' if phone else f'{line}.'

    if council:
        # No estimate. A nought would read as "no rates are payable", which is
        # a different and much more damaging claim than "we have not worked it
        # out", so nothing is quoted at all.
        name = council_the(council.name)
        phone = (council.phone or '').strip()
        line = (f'{audience} are advised to contact {name} to confirm the '
                f'business rates payable.')
        return f'{line} Their business rates team can be reached on {phone}.' if phone else line

    # Guessing a council from a postcode would put another borough's telephone
    # number on a brochure. Nothing is guessed.
    return (f'{audience} are advised to make their own enquiries with the '
            f'relevant local authority to confirm the business rates payable.')


def rates_summary(prop):
    """Everything the rates screens and the particulars preview need to show.

    Read only. It reports what is on record, including that nothing is.
    """
    current = prop.current_rates if prop else None
    amount = prop.rates_for_brochure if prop else None
    multiplier = None
    if current and current.multiplier_value is not None:
        multiplier = {
            'value': br.multiplier_str(current.multiplier_value),
            'name': current.multiplier_name,
            'type': current.multiplier_type,
            'overridden': bool(current.multiplier_overridden),
            'reason': current.override_reason,
        }
    return {
        'council': prop.council if prop else None,
        'council_name': prop.council.name if prop and prop.council else None,
        'council_phone': (prop.council.phone if prop and prop.council else None),
        'tax_year': current.tax_year if current else None,
        'rateable_value': current.rateable_value if current else None,
        'rateable_value_display': br.money(current.rateable_value) if current else None,
        'multiplier': multiplier,
        'base': current.base_payable if current else None,
        'estimated': current.estimated_payable if current else None,
        'estimated_display': (br.money(current.estimated_payable)
                              if current and current.estimated_payable is not None else None),
        'monthly_display': (br.money(current.monthly_payable)
                            if current and current.estimated_payable is not None else None),
        'calculated_on': current.calculated_on if current else None,
        'calculated_by': current.calculated_by if current else None,
        'brochure_amount': brochure_money(amount) if amount is not None else None,
        'history': [c for c in (prop.rates_calculations if prop else []) if not c.is_current],
    }


def years_with_multipliers():
    """Tax years that actually have a multiplier on record, newest first."""
    rows = (db.session.query(RatesMultiplier.tax_year)
            .filter_by(active=True).distinct().all())
    return sorted({r[0] for r in rows}, reverse=True)


def default_tax_year():
    """The year the calculator should open on.

    The current one where it has multipliers, and otherwise the most recent
    year that does. Opening on a year with nothing on record leaves no
    multiplier to choose and no figure can be produced, which reads as the
    calculator being broken rather than as the table needing next year's
    figures.
    """
    today = date.today()
    current = br.tax_year_of(today)
    have = years_with_multipliers()
    if current in have or not have:
        return current
    earlier = [y for y in have if y <= current]
    return earlier[0] if earlier else have[-1]


def rates_form_context():
    """The years and multipliers the calculator may offer."""
    today = date.today()
    # Every year worth offering, plus any year already on record, so an older
    # calculation can still be opened on the year it was made for.
    years = sorted(set(br.tax_year_options(today)) | set(years_with_multipliers()),
                   reverse=True)
    return {
        'tax_years': years,
        'default_tax_year': default_tax_year(),
        # The year we are actually in. Where the calculator has had to fall
        # back to an earlier one, the page says so rather than presenting a
        # last-year figure as though it were current.
        'this_tax_year': br.tax_year_of(today),
        'years_with_multipliers': years_with_multipliers(),
        'multipliers': (RatesMultiplier.query.filter_by(active=True)
                        .order_by(RatesMultiplier.tax_year.desc(),
                                  RatesMultiplier.name).all()),
    }


app.jinja_env.globals['rates_summary'] = rates_summary
app.jinja_env.globals['rates_paragraph'] = rates_paragraph
app.jinja_env.globals['councils'] = councils


def property_address_line(prop):
    """The address as it should read on a brochure.

    The postcode is added only when the address does not already end with it —
    plenty of records have it typed into the address line, and repeating it
    reads as carelessness on a marketing document.
    """
    if not prop:
        return ''
    address = (prop.address or '').strip().rstrip(',').strip()
    postcode = (prop.postcode or '').strip()
    if not postcode:
        return address
    if not address:
        return postcode
    squash = lambda v: v.replace(' ', '').replace(',', '').upper()
    if squash(address).endswith(squash(postcode)):
        return address
    return f'{address}, {postcode}'


def particulars_data(project):
    """Everything the particulars need, gathered from the CRM.

    Read only. Nothing is written back, nothing is invented, and nothing
    confidential goes near a marketing document: no notes, no commission, no
    client contact details, no activity history.
    """
    import particulars as pp
    prop = project.property
    listing = (project.project_listings[0]
               if getattr(project, 'project_listings', None) else None)

    def first(*values):
        for v in values:
            if v not in (None, '', 0):
                return v
        return None

    # Rent and price are different things and are never merged into one line.
    # A custom wording — "Offers in excess of…", "£25 per sq ft" — is the
    # office's own and is used as written.
    instruction = marketing_instruction(project, listing)
    for_sale = bool(instruction and 'FOR SALE' in instruction)
    to_let = bool(instruction and 'TO LET' in instruction)

    def money_or_application(value, custom, on_application):
        if custom:
            return clean_strapline(custom)
        if value:
            return f'£{float(value):,.0f}'
        return 'Upon application' if on_application else None

    rent = price_to_buy = None
    if listing:
        if to_let:
            rent = money_or_application(
                listing.listing_price if listing.listing_price_unit != 'sale' else None,
                listing.price_display if listing.listing_price_unit != 'sale' else None,
                listing.rent_on_application)
            if rent and listing.listing_price and listing.listing_price_unit == 'pa' \
                    and not listing.price_display:
                rent = f'{rent} per annum'
            elif rent and listing.listing_price_unit == 'pcm' and not listing.price_display:
                rent = f'{rent} per calendar month'
        if for_sale:
            price_to_buy = money_or_application(
                listing.sale_price or (listing.listing_price
                                       if listing.listing_price_unit == 'sale' else None),
                listing.sale_price_display or (
                    listing.price_display if listing.listing_price_unit == 'sale' else None),
                False)

    size = first(getattr(listing, 'total_size', None),
                 getattr(listing, 'size', None),
                 getattr(prop, 'size', None))
    size_line = None
    if size:
        size_line = f'Approx {size:,.0f} sq ft – {size * 0.092903:,.0f} sq m'

    # Still read, because the instruction's own pages say who is running it.
    earner = User.query.get(project.fee_earner_id) if project.fee_earner_id else None

    # One agent on every brochure, whoever the instruction is booked to. The
    # fee earner is who the office credits with the work, which is a different
    # question from who an enquirer should ring, and the brochure answers the
    # second. The mobile comes directly under the name, above the office line.
    contact_lines = [pp.AGENT['name'],
                     f"M: {pp.AGENT['mobile']}",
                     f"T: {pp.COMPANY['phone']}",
                     pp.AGENT['email'],
                     pp.COMPANY['website']]

    # The strapline is the headline. It is the one line the office has chosen
    # for this property, and the same line Zoopla is sent, so the brochure and
    # the portal never say different things. With none written, the type and
    # the instruction stand in on the brochure only — Zoopla is sent nothing
    # rather than something invented.
    headline = clean_strapline(getattr(listing, 'strapline', None)) or ' / '.join(
        [p for p in [(prop.property_type if prop else None),
                     (project.instruction_type or '').replace(' – Available', '')]
         if p])

    return {
        'headline': cover_wording(
            getattr(listing, 'strapline', None) or headline, instruction
        ) or headline or 'Property',
        'address': property_address_line(prop),
        'size_line': size_line,
        'description': first(getattr(listing, 'blurb', None),
                             getattr(prop, 'description', None)),
        'location': first(getattr(listing, 'location_description', None),
                          getattr(project, 'location_description', None)),
        # Bullets from the Key Terms field alone. The strapline, the
        # description, the location and the instruction type are all separate
        # fields and none of them stands in for this one when it is empty.
        'key_terms': key_terms_list(getattr(listing, 'key_terms', None),
                                    limit=KEY_TERMS_MAX),
        'key_terms_all': key_terms_list(getattr(listing, 'key_terms', None)),
        'instruction': instruction,
        'cover_line': cover_wording(getattr(listing, 'strapline', None), instruction),
        'rent': rent,
        'price_to_buy': price_to_buy,
        'for_sale': for_sale,
        'to_let': to_let,
        'rates': rates_paragraph(prop, instruction) if prop else None,
        'rates_council': (prop.council.name if prop and prop.council else None),
        'rates_phone': (prop.council.phone if prop and prop.council else None),
        'rates_amount': (brochure_money(prop.rates_for_brochure)
                         if prop and prop.rates_for_brochure is not None else None),
        'rateable_value_note': (
            'Included' if getattr(listing, 'rateable_value_na', False) else
            (f"Rateable value {money_gbp(listing.rateable_value)}"
             if listing and listing.rateable_value else None)),
        'service_charge': _listing_service_charge(listing),
        'epc': getattr(listing, 'epc_band', None),
        'accommodation': size_line,
        'specification': getattr(listing, 'build_status', None),
        'use_class': getattr(listing, 'use_class', None),
        'transport': None,
        'viewing': None,
        'map': None,
        'floorplan': (listing.floor_plan_data if listing and
                      getattr(listing, 'floor_plan_data', None) else None),
        'contact_lines': contact_lines,
        'fee_earner': earner.display_name if earner else None,
        'strapline': clean_strapline(getattr(listing, 'strapline', None)),
    }


# The fee earner was once listed here, because the brochure printed whoever
# the instruction was booked to. It now always names the same agent, so an
# instruction with no fee earner set is no longer a gap in the document.
PARTICULARS_ESSENTIALS = [
    ('address', 'Property address'), ('description', 'Description'),
    ('location', 'Location'), ('size_line', 'Floor area'),
]


def project_floorplans(project):
    """Every floorplan available for a project, newest source first.

    A floorplan may have been attached to the instruction or to the property
    itself. Both are offered; nothing is invented and no photograph is ever
    passed off as a floorplan.
    """
    out = []
    listing = (project.project_listings[0]
               if getattr(project, 'project_listings', None) else None)
    if listing and listing.floor_plan_data:
        out.append({'key': f'listing-{listing.id}',
                    'name': listing.floor_plan_filename or 'Floorplan (instruction)',
                    'source': 'Instruction', 'data': listing.floor_plan_data})
    prop = project.property
    if prop and prop.floor_plan_data:
        out.append({'key': f'property-{prop.id}',
                    'name': prop.floor_plan_filename or 'Floorplan (property)',
                    'source': 'Property', 'data': prop.floor_plan_data})
    # A floorplan saved as a document, filed under photographs and images.
    for doc in (getattr(project, 'documents', None) or []):
        name = (getattr(doc, 'filename', '') or '').lower()
        if 'floor' in name and getattr(doc, 'file_data', None):
            out.append({'key': f'document-{doc.id}',
                        'name': doc.filename, 'source': 'Documents',
                        'data': doc.file_data})
    return out


def chosen_floorplans(project, keys=None):
    """The floorplans the user picked, in the order they picked them."""
    available = {f['key']: f for f in project_floorplans(project)}
    if not keys:
        first = next(iter(available.values()), None)
        return [first] if first else []
    picked = []
    for key in keys:
        found = available.get(key)
        if found and found not in picked:
            picked.append(found)
    return picked[:2]


def particulars_gaps(data, photo_count):
    """What is missing that a brochure really ought to carry.

    Reported so somebody can decide, never filled in. A particulars document
    with an invented figure on it would be worse than one with a gap.
    """
    missing = [label for key, label in PARTICULARS_ESSENTIALS if not data.get(key)]
    # What a brochure needs depends on how the property is being marketed. A
    # letting wants a rent; a sale wants a price; a unit offered both ways
    # wants both, and neither figure ever stands in for the other.
    if not data.get('instruction'):
        missing.append('Marketing instruction (For Sale or To Let)')
    if data.get('to_let') and not data.get('rent'):
        missing.append('Rent')
    if data.get('for_sale') and not data.get('price_to_buy'):
        missing.append('Sale price')
    # Without a billing authority the brochure cannot name a council or print a
    # number, so it falls back to a general disclaimer. That is a decision for
    # somebody to make knowingly, not something to discover afterwards.
    if not data.get('rates_council'):
        missing.append('Local authority (the rates note will name no council)')
    # Nothing is substituted for the key terms, so their absence is reported
    # rather than papered over with another field.
    if not data.get('key_terms'):
        missing.append('Key Terms missing')
    if photo_count == 0:
        missing.append('Photographs')
    return missing


# ── Solicitors ───────────────────────────────────────────────────────────────

def solicitors():
    """Every solicitor on record, in the order they should be offered."""
    return (Contact.query.filter(Contact.contact_type == 'Solicitor')
            .order_by(Contact.last_name, Contact.first_name).all())


app.jinja_env.globals['solicitors'] = solicitors


def _address_lines(raw, postcode=None):
    """An address written out a line at a time, blanks dropped."""
    lines = [clean_invoice_text(part) for part in
             str(raw or '').replace('\r\n', '\n').replace('\r', '\n')
             .replace(',', '\n').split('\n')]
    lines = [l for l in lines if l]
    postcode = clean_invoice_text(postcode)
    if postcode and postcode not in lines:
        lines.append(postcode)
    return lines


def contact_address_lines(contact, which='business'):
    """An address to write against a contact.

    'business' is the firm they are at -- the organisation's, where an invoice
    address is recorded in preference to the registered one. 'personal' is
    where the person themselves lives, which is what an individual landlord is
    invoiced at. Neither is copied onto the other: each is recorded once, where
    it belongs.
    """
    if contact is None:
        return []
    if which == 'personal':
        return _address_lines(getattr(contact, 'address', None),
                              getattr(contact, 'postcode', None))
    org = getattr(contact, 'organisation', None)
    if org is None:
        return []
    return _address_lines(
        getattr(org, 'invoice_address', None)
        or getattr(org, 'registered_address', None)
        or getattr(org, 'trading_address', None)
        or getattr(org, 'address', None),
        getattr(org, 'postcode', None))


def solicitor_block(contact, typed_name='', typed_firm='',
                    typed_phone='', typed_email=''):
    """A solicitor as the Heads of Terms set them out.

    The contact on record if one is chosen -- their name, what they do, the
    firm and its registered office -- and otherwise whatever was typed on the
    transaction before there was anybody to point at.
    """
    if contact is None:
        return '\n'.join(x for x in [
            clean_invoice_text(typed_name), clean_invoice_text(typed_firm),
            f'Tel: {clean_invoice_text(typed_phone)}' if typed_phone else '',
            f'Email: {clean_invoice_text(typed_email)}' if typed_email else '',
        ] if x)

    org = getattr(contact, 'organisation', None)
    parts = [clean_invoice_text(f'{contact.first_name} {contact.last_name}'),
             clean_invoice_text(getattr(contact, 'job_title', None))]
    if org is not None:
        parts.append(clean_invoice_text(getattr(org, 'legal_name', None)
                                        or org.name))
    parts += contact_address_lines(contact)
    if contact.phone:
        parts.append(f'Tel: {clean_invoice_text(contact.phone)}')
    if contact.email:
        parts.append(f'Email: {clean_invoice_text(contact.email)}')
    return '\n'.join(p for p in parts if p)


@app.route('/transactions/<int:id>/solicitor', methods=['POST'])
@requires('edit')
def transaction_add_solicitor(id):
    """Add a solicitor from the transaction, without leaving the page.

    Only what a solicitor needs: who they are, what they do, the firm and its
    registered office. The firm is an organisation, so the address is recorded
    once and every solicitor there reads the same one.
    """
    t = Transaction.query.get_or_404(id)
    first = (request.form.get('sol_first') or '').strip()
    last = (request.form.get('sol_last') or '').strip()
    side = (request.form.get('sol_side') or '').strip()
    if not first or not last:
        flash('A solicitor needs a first and last name.', 'error')
        return redirect(url_for('transaction_detail', id=id))

    firm_name = (request.form.get('sol_firm') or '').strip()
    org = None
    if firm_name:
        org = Organisation.query.filter(
            db.func.lower(Organisation.name) == firm_name.lower()).first()
        if org is None:
            org = Organisation(name=firm_name)
            db.session.add(org)
        address = (request.form.get('sol_address') or '').strip()
        if address and not org.registered_address:
            org.registered_address = address
        db.session.flush()

    contact = Contact(
        first_name=first, last_name=last,
        job_title=(request.form.get('sol_title') or '').strip() or None,
        email=(request.form.get('sol_email') or '').strip() or None,
        phone=(request.form.get('sol_phone') or '').strip() or None,
        contact_type='Solicitor',
        organisation_id=org.id if org is not None else None)
    db.session.add(contact)
    db.session.flush()

    if side == 'other':
        t.other_solicitor_contact_id = contact.id
    else:
        t.client_solicitor_contact_id = contact.id
    db.session.commit()
    audit('create', entity='Contact', entity_id=contact.id,
          detail=f'Solicitor added from transaction {t.reference or t.id}')
    flash(f'{first} {last} added as a solicitor and put on this deal.',
          'success')
    return redirect(url_for('transaction_detail', id=id))


# ── Heads of Terms ───────────────────────────────────────────────────────────

# Wording that is the same on every set of terms. Prefilled so it is there to
# read and change, not because the CRM knows anything about this deal.
HOT_STANDARD = {
    'vat': ('All rents, insurance contributions and other sums stated in these '
            'Heads of Terms are exclusive of VAT, where applicable.'),
    'legal_costs': ('Each party will be responsible for their own legal and '
                    'professional costs.'),
}


def _hot_block(*parts):
    """A party block: the lines that are there, in order, blanks dropped."""
    return '\n'.join(clean_invoice_text(p) for p in parts
                      if clean_invoice_text(p))


def _contact_block(contact, fallback_name=''):
    """A contact as the terms set them out: name first, then the address."""
    if contact is None:
        return clean_invoice_text(fallback_name)
    # The firm's name where the contact has one, since a party to a lease is
    # usually the company rather than the person signing for it.
    org = getattr(contact, 'organisation', None)
    name = ((getattr(org, 'legal_name', None) or org.name) if org is not None
            else ' '.join(x for x in [getattr(contact, 'first_name', ''),
                                      getattr(contact, 'last_name', '')] if x))
    return '\n'.join(x for x in
                     [clean_invoice_text(name or fallback_name)]
                     + contact_address_lines(contact) if x)


def _hot_date(value):
    """A date the way the terms write it: 21st October 2026."""
    if not value:
        return ''
    day = value.day
    if 11 <= day % 100 <= 13:
        suffix = 'th'
    else:
        suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')
    return f'{day}{suffix} {value:%B %Y}'


def _hot_years(start, end):
    """The length of a lease in whole years, where both dates are known."""
    if not start or not end:
        return None
    years = round((end - start).days / 365.25)
    return years if years > 0 else None


def hot_defaults(t):
    """Fill the Heads of Terms from the transaction and what it links to.

    The transaction is the main source; anything it does not hold is looked up
    on the instruction, the property and the contacts behind them. Nothing is
    invented -- a term the CRM has no answer for comes back blank for the user
    to write, and a blank term is not printed.
    """
    project = t.project
    prop = t.property
    letting = not t.is_sale

    address = _hot_block(getattr(prop, 'address', None),
                         getattr(prop, 'town', None),
                         getattr(prop, 'postcode', None)) if prop else ''
    address_one_line = ', '.join(address.split('\n'))

    # The two sides. The instruction's client contact carries an address; the
    # names typed on the transaction are the fallback.
    client_contact = getattr(project, 'client_contact', None) if project else None
    owner_name = (t.landlord if letting else t.vendor) or \
        (getattr(project, 'client', None) if project else '') or \
        (getattr(project, 'landlord_name', None) if project else '')
    taker_name = (t.tenant if letting else t.purchaser) or ''

    lessor = _contact_block(client_contact, owner_name)
    lessee = clean_invoice_text(taker_name)

    # The solicitor chosen on the deal, with their firm and its registered
    # office; otherwise whatever was typed before there was one to choose.
    lessor_sol = solicitor_block(
        t.client_solicitor_contact, t.client_solicitor, t.client_solicitor_firm,
        t.client_solicitor_phone, t.client_solicitor_email)
    lessee_sol = solicitor_block(
        t.other_solicitor_contact, t.other_solicitor, t.other_solicitor_firm,
        t.other_solicitor_phone, t.other_solicitor_email)

    # Demise: what was recorded, else the part of the building and the address.
    demise = clean_invoice_text(t.demise_description)
    if not demise and address_one_line:
        part = clean_invoice_text(t.part_or_floor)
        demise = f'{part} at {address_one_line}.' if part else f'{address_one_line}.'

    # Term and lease.
    years = _hot_years(t.lease_start, t.lease_end)
    term = f'{years} years from the lease commencement date.' if years else ''
    lease_bits = []
    if years:
        lease_bits.append(f'A new lease for a term of {years} years from the '
                          'lease commencement date')
    if t.next_break_date and not t.no_break:
        lease_bits.append('with a tenant break option at '
                          + _hot_date(t.next_break_date))
    elif clean_invoice_text(t.break_clause):
        lease_bits.append('with a break option: '
                          + clean_invoice_text(t.break_clause))
    lease = ', '.join(lease_bits) + '.' if lease_bits else ''
    if lease and clean_invoice_text(t.lt_act):
        lease += f' The lease will be {clean_invoice_text(t.lt_act).lower()} the ' \
                 'Landlord and Tenant Act 1954.'

    completion = _hot_date(t.target_completion or t.expected_completion_date
                           or t.lease_start)

    rent_value = t.agreed_value if letting else None
    rent_value = rent_value or t.rent_pa
    rent = (f'£{float(rent_value):,.2f} per annum, exclusive of VAT.'
            if rent_value else '')

    review = ''
    if t.no_review:
        review = 'None.'
    elif t.next_review_date:
        review = _hot_date(t.next_review_date)
        if clean_invoice_text(t.review_type):
            review += f' ({clean_invoice_text(t.review_type)})'
        review += '.'
    elif clean_invoice_text(t.review_type):
        review = clean_invoice_text(t.review_type) + '.'

    rent_free = ''
    if t.incentive_years:
        months = round(float(t.incentive_years) * 12)
        rent_free = (f'{months} months from the lease commencement date.'
                     if months else 'None.')

    repair = ''
    if clean_invoice_text(t.repair):
        repair = f'{clean_invoice_text(t.repair)}.'

    alienation = ''
    if clean_invoice_text(t.alienation):
        alienation = f'{clean_invoice_text(t.alienation)}.'

    use = ''
    if clean_invoice_text(t.primary_use_class):
        use = f'Use Class {clean_invoice_text(t.primary_use_class)}.'

    # Rates, where the property carries them.
    service = ''
    rateable = getattr(prop, 'rateable_value', None)   # held in pence
    if rateable:
        service = (f'The current Rateable Value is £{float(rateable) / 100:,.0f}. '
                   'The tenant will be responsible for business rates and '
                   'utilities. All sums are exclusive of VAT.')

    lt_act = ''
    if clean_invoice_text(t.lt_act):
        lt_act = (f'The lease will be {clean_invoice_text(t.lt_act).lower()} the '
                  'security of tenure provisions of the Landlord and Tenant '
                  'Act 1954.')

    # Who is dealing with it.
    earner = None
    try:
        if t.fee_earner_id:
            earner = User.query.get(t.fee_earner_id)
    except Exception:
        earner = None
    # The user record carries a name but no phone or email, so only the office
    # number is filled in; the rest is left for the review page.
    dealt = _hot_block(
        ((earner.full_name or earner.username) if earner is not None else None)
        or clean_invoice_text(t.fee_earner),
        '020 7349 6666',
        _hot_date(date.today()))

    return {
        'property_address': address,
        'lessor': lessor,
        'lessee': lessee,
        'lessor_solicitor': lessor_sol,
        'lessee_solicitor': lessee_sol,
        'demise': demise,
        'lease': lease,
        'completion': completion,
        'rent': rent,
        'term': term,
        'rent_review': review,
        'rent_deposit': '',
        'rent_free': rent_free,
        'insurance': '',
        'repair': repair,
        'alterations': '',
        'alienation': alienation,
        'service_charge': service,
        'vat': HOT_STANDARD['vat'],
        'access': '',
        'permitted_use': use,
        'legal_costs': HOT_STANDARD['legal_costs'],
        'lt_act': lt_act,
        'dealt_with': dealt,
    }


def _hot_from_form(form):
    """Read the review page back. Every term is whatever the user left in it."""
    import hot_document as H
    keys = (['property_address', 'dealt_with']
            + [k for k, _ in H.PARTY_ORDER] + [k for k, _ in H.TERM_ORDER])
    return {k: (form.get(k) or '') for k in keys}


@app.route('/transactions/<int:id>/heads-of-terms', methods=['GET'])
@requires('edit')
def transaction_hot_start(id):
    """The Heads of Terms, filled in from the deal, ready to be read over."""
    t = Transaction.query.get_or_404(id)
    import hot_document as H
    return render_template(
        'transactions/heads_of_terms.html', t=t, values=hot_defaults(t),
        parties=H.PARTY_ORDER, terms=H.TERM_ORDER)


@app.route('/transactions/<int:id>/heads-of-terms/preview', methods=['POST'])
@requires('edit')
def transaction_hot_preview(id):
    """The terms as they stand, shown in the page rather than downloaded."""
    Transaction.query.get_or_404(id)
    import hot_document as H
    data = _hot_from_form(request.form)
    from flask import send_file
    return send_file(io.BytesIO(H.build_heads_of_terms(data)),
                     mimetype='application/pdf',
                     download_name=H.heads_of_terms_filename(data),
                     as_attachment=False)


@app.route('/transactions/<int:id>/heads-of-terms/download', methods=['POST'])
@requires('edit')
def transaction_hot_download(id):
    """Generate the Heads of Terms and hand them over as a PDF."""
    t = Transaction.query.get_or_404(id)
    import hot_document as H
    data = _hot_from_form(request.form)
    if not H.lines_of(data.get('property_address')):
        flash('Nothing was generated. The terms still need the property '
              'address. What you typed has been kept.', 'error')
        return redirect(url_for('transaction_hot_start', id=id))
    pdf = H.build_heads_of_terms(data)
    audit('export', entity='Transaction', entity_id=id,
          detail=f'Heads of Terms generated ({len(pdf)} bytes)')
    from flask import send_file
    return send_file(io.BytesIO(pdf), mimetype='application/pdf',
                     download_name=H.heads_of_terms_filename(data),
                     as_attachment=True)


@app.route('/transactions/<int:id>/heads-of-terms/save', methods=['POST'])
@requires('edit')
def transaction_hot_save(id):
    """Generate the terms and file them against the transaction."""
    t = Transaction.query.get_or_404(id)
    import hot_document as H
    data = _hot_from_form(request.form)
    if not H.lines_of(data.get('property_address')):
        flash('Nothing was saved. The terms still need the property address. '
              'What you typed has been kept.', 'error')
        return redirect(url_for('transaction_hot_start', id=id))
    pdf = H.build_heads_of_terms(data)
    name = H.heads_of_terms_filename(data)
    # Filed against the deal. Nothing on the review page is written back to
    # the transaction, the instruction or the contacts.
    db.session.add(TransactionDocument(
        transaction_id=id, kind='Terms', filename=name,
        data=pdf, size=len(pdf), uploaded_by=getattr(current_user, 'username', None)))
    db.session.commit()
    audit('create', entity='Transaction', entity_id=id,
          detail=f'Heads of Terms filed ({name})')
    flash(f'{name} filed against this transaction.', 'success')
    return redirect(url_for('transaction_detail', id=id))


# ── Invoices ─────────────────────────────────────────────────────────────────

# The invoice number. Only the five figures in the middle ever change.
INVOICE_NUMBER_PREFIX = 'CL/'
INVOICE_NUMBER_SUFFIX = 'C/KC'
INVOICE_NUMBER_SERIES = 'invoice'
INVOICE_NUMBER_START = 40067          # the first number the CRM issues


def format_invoice_number(number):
    """Build an invoice number, e.g. 40066 -> CL/40066C/KC.

    The one place the shape is decided, so nothing can drift from it.
    """
    return f'{INVOICE_NUMBER_PREFIX}{int(number)}{INVOICE_NUMBER_SUFFIX}'


def _invoice_counter(lock=False):
    """The invoice series' counter row, created at the starting number.

    Seeded one below the first number to issue, so the first allocation comes
    out as INVOICE_NUMBER_START itself.
    """
    q = db.session.query(RefCounter).filter_by(name=INVOICE_NUMBER_SERIES)
    if lock and db.engine.dialect.name == 'postgresql':
        q = q.with_for_update()
    row = q.one_or_none()
    if row is None:
        db.session.add(RefCounter(name=INVOICE_NUMBER_SERIES,
                                  value=INVOICE_NUMBER_START - 1))
        db.session.flush()
        row = q.one_or_none()
    return row


def peek_invoice_number():
    """The number the next invoice will carry, without using it up.

    For showing on the form and in a preview. Nothing is consumed, so looking
    at an invoice never burns a number.
    """
    row = _invoice_counter()
    return format_invoice_number((row.value or 0) + 1)


def allocate_invoice_number():
    """Take the next invoice number and keep it.

    The counter row is read with its row locked on Postgres, so two invoices
    generated at the same moment queue rather than both reading the same
    number. It is a high-water mark, not a count: it only moves forward, so a
    deleted or cancelled invoice's number is retired rather than reissued, and
    the series always continues from the highest already given out.

    The caller's commit is what makes the number permanent.
    """
    row = _invoice_counter(lock=True)
    row.value = (row.value or 0) + 1
    db.session.flush()
    return format_invoice_number(row.value)


def invoice_fee_basis(project):
    """What the fee is charged on, and the fee the firm agreed to charge.

    Read in order of how specific the record is: the transaction on this
    instruction knows the deal that actually happened, so it is believed over
    the instruction's own headline fee, which in turn is believed over the
    asking price on the listing. Nothing is invented -- a figure the CRM does
    not hold comes back as None and the form shows it blank.

    Returns a dict: kind, amount, amount_source, fee_mode, fee_percent,
    fee_fixed and fee_source.
    """
    out = {'kind': 'sale' if project_ref_series(project.instruction_type) == 'sale'
           else 'letting',
           'amount': None, 'amount_source': '',
           'fee_mode': 'percent', 'fee_percent': None, 'fee_fixed': None,
           'fee_source': ''}

    # The deal, if one has been recorded. Prefer the one furthest along, then
    # the most recent, so a superseded draft never outranks the real thing.
    deal = None
    try:
        deals = Transaction.query.filter_by(project_id=project.id).all()
        if deals:
            rank = {name: n for n, name in enumerate(TRANSACTION_STATUSES)}
            deal = sorted(
                deals,
                key=lambda t: (t.agreed_value is not None,
                               rank.get(t.status or '', -1),
                               t.id))[-1]
    except Exception:
        deal = None

    if deal is not None:
        out['kind'] = deal.deal_kind
        for value, where in ((deal.agreed_value, 'the agreed figure on the transaction'),
                             (deal.rent_pa, 'the rent on the transaction'),
                             (deal.value, 'the value on the transaction')):
            if value:
                out['amount'], out['amount_source'] = value, where
                break
        if deal.fee_type == 'Fixed' and deal.fixed_fee:
            out.update(fee_mode='fixed', fee_fixed=deal.fixed_fee,
                       fee_source='the fixed fee on the transaction')
        elif deal.fee_percent:
            out.update(fee_mode='percent', fee_percent=deal.fee_percent,
                       fee_source='the fee percentage on the transaction')

    # The instruction's own agreed fee, where the deal did not carry one.
    if not out['fee_source']:
        if project.fee_fixed:
            out.update(fee_mode='fixed', fee_fixed=project.fee_fixed,
                       fee_source='the fixed fee on the instruction')
        elif project.fee_percent:
            out.update(fee_mode='percent', fee_percent=project.fee_percent,
                       fee_source='the fee percentage on the instruction')

    # The asking price, where no deal figure has been recorded. Only the unit
    # that matches the kind of deal: a monthly rent is not an annual one.
    if out['amount'] is None:
        listings = getattr(project, 'project_listings', None) or []
        for lst in listings:
            price, unit = lst.listing_price, (lst.listing_price_unit or '').lower()
            if not price:
                continue
            if out['kind'] == 'sale' and unit == 'sale':
                out['amount'], out['amount_source'] = price, 'the asking price on the listing'
                break
            if out['kind'] == 'letting' and unit == 'pa':
                out['amount'], out['amount_source'] = price, 'the asking rent on the listing'
                break
            if out['kind'] == 'letting' and unit == 'pcm':
                out['amount'] = price * 12
                out['amount_source'] = 'the asking rent on the listing, as a year'
                break

    return out


def invoice_defaults(project):
    """Fill an invoice from what the CRM already knows about the project.

    Everything here is a starting point the user can overwrite on the form, and
    nothing typed on the form is written back: changing the fee on an invoice
    changes that invoice only, never the fee agreed on the instruction.

    Nothing is invented. A field the CRM has no answer for is left blank rather
    than guessed at, so an invoice never goes out carrying a made-up figure.
    """
    prop = project.property if project else None
    contact = getattr(project, 'client_contact', None)

    # Who it is addressed to: the linked contact if there is one, else the
    # name typed on the project.
    name = ''
    person_name = ''
    address_lines = []
    personal_lines = []
    if contact is not None:
        org = getattr(contact, 'organisation', None)
        person_name = clean_invoice_text(
            ' '.join(x for x in [getattr(contact, 'first_name', ''),
                                 getattr(contact, 'last_name', '')] if x))
        # The company's name where there is one: a landlord invoiced as a
        # business is the company, not the person who signs for it.
        name = clean_invoice_text(
            (getattr(org, 'legal_name', None) or getattr(org, 'name', None)
             if org is not None else None) or person_name)
        # Both addresses the CRM holds, so the form can offer the choice. The
        # person's own address lives on their contact; the company's on their
        # organisation. Neither is copied onto the other.
        address_lines = contact_address_lines(contact, 'business')
        personal_lines = contact_address_lines(contact, 'personal')
    if not name:
        name = clean_invoice_text(project.client or project.landlord_name)

    # What it relates to: the property on the project.
    property_line = ''
    if prop is not None:
        bits = [clean_invoice_text(prop.address)]
        for attr in ('town', 'postcode'):
            value = clean_invoice_text(getattr(prop, attr, None))
            if value and value not in bits:
                bits.append(value)
        property_line = ',  '.join(b for b in bits if b)

    basis = invoice_fee_basis(project)
    letting = basis['kind'] == 'letting'
    amount = basis['amount']

    # The fee itself, worked out the way the invoice sets it out.
    net = None
    if basis['fee_mode'] == 'fixed' and basis['fee_fixed']:
        net = round(float(basis['fee_fixed']), 2)
    elif basis['fee_percent'] and amount:
        net = round(float(amount) * float(basis['fee_percent']) / 100.0, 2)

    # The two lines that describe the fee, in the firm's own wording.
    if basis['fee_mode'] == 'fixed' and basis['fee_fixed']:
        fee_label = 'Our fee as agreed'
    elif basis['fee_percent']:
        what = 'the annual rental' if letting else 'the sale price'
        fee_label = (f"Our fee calculated at {float(basis['fee_percent']):g}% "
                     f"of {what}")
    else:
        fee_label = 'Our fee'

    description = ''
    if property_line:
        if amount:
            figure = f'£{float(amount):,.2f}'
            tail = (f'at a rental of {figure} pa.' if letting
                    else f'at a sale price of {figure}.')
        else:
            tail = ''
        kind_word = 'letting' if letting else 'sale'
        description = clean_invoice_text(
            f'Agreed {kind_word} fee of {property_line} {tail}')

    return {
        'next_number': peek_invoice_number(),
        'issued_on': date.today().isoformat(),
        'client_name': name,
        'client_address': '\n'.join(address_lines or personal_lines),
        # What the form offers to switch between: a landlord invoiced as a
        # company and one invoiced as a person need different addresses, and
        # the CRM holds each in its own place.
        'business_name': name,
        'business_address': '\n'.join(address_lines),
        'personal_name': person_name or name,
        'personal_address': '\n'.join(personal_lines),
        'address_kind': 'business' if address_lines else 'personal',
        'property_line': property_line,
        'description': description,
        'fee_label': fee_label,
        'deal_kind': basis['kind'],
        'basis_amount': '' if amount is None else f'{float(amount):.2f}',
        'amount_source': basis['amount_source'],
        'fee_mode': basis['fee_mode'],
        'fee_percent': ('' if basis['fee_percent'] is None
                        else f"{float(basis['fee_percent']):g}"),
        'fee_fixed': ('' if basis['fee_fixed'] is None
                      else f"{float(basis['fee_fixed']):.2f}"),
        'fee_source': basis['fee_source'],
        'net': '' if net is None else f'{net:.2f}',
        'vat_rate': '20',
    }


def clean_invoice_text(value):
    """Trim a value for the invoice form, treating None as blank."""
    return ' '.join(str(value).split()) if value else ''


def _invoice_from_form(form):
    """Read the invoice form into the shape the generator wants.

    The fee is worked out here as well as in the browser, so an invoice is the
    same whether or not the scripting ran: a net amount typed in by hand wins,
    and otherwise it is the fixed fee or the percentage of the rent or price.
    Nothing read here is written back to the project -- an adjustment made on
    this form applies to this invoice alone.
    """
    issued = _parse_date(form.get('issued_on')) or date.today()

    net = _fnum(form.get('net'))
    if net in (None, ''):
        if (form.get('fee_mode') or 'percent') == 'fixed':
            net = _fnum(form.get('fee_fixed'))
        else:
            basis = _fnum(form.get('basis_amount'))
            percent = _fnum(form.get('fee_percent'))
            if basis not in (None, '') and percent not in (None, ''):
                net = round(float(basis) * float(percent) / 100.0, 2)

    return {
        # The number is never taken from the form; the caller sets it.
        'reference': '',
        'issued_on': issued,
        'client_name': (form.get('client_name') or '').strip(),
        'client_address': form.get('client_address') or '',
        'property_line': (form.get('property_line') or '').strip(),
        'description': form.get('description') or '',
        'fee_label': (form.get('fee_label') or '').strip() or 'Our fee',
        'net': net,
        'vat_rate': _fnum(form.get('vat_rate')),
        'vat': _fnum(form.get('vat')),
        'total': _fnum(form.get('total')),
    }


def _invoice_missing(data):
    """What the invoice cannot sensibly go out without."""
    gaps = []
    if not data.get('client_name'):
        gaps.append('who the invoice is addressed to')
    if not data.get('property_line'):
        gaps.append('the property it relates to')
    if data.get('net') in (None, ''):
        gaps.append('the net amount')
    return gaps


def _record_invoice_against_transaction(project, data, number):
    """Put the invoice on the deal, so the firm's figures know it was raised.

    Billed this month counts a transaction with an invoice date on it. Raising
    an invoice here used to leave that date empty, so an invoice the CRM had
    produced itself never reached the figures.

    The deal is the one the fee was read from, chosen the same way: the
    transaction furthest along, then the most recent. Only the invoice date,
    number and the fee actually invoiced are written -- the agreed fee on the
    instruction is not touched.
    """
    if project is None:
        return None
    try:
        deals = Transaction.query.filter_by(project_id=project.id).all()
        if not deals:
            return None
        rank = {name: n for n, name in enumerate(TRANSACTION_STATUSES)}
        deal = sorted(deals, key=lambda t: (rank.get(t.status or '', -1), t.id))[-1]
    except Exception:
        return None

    deal.invoice_date = data.get('issued_on') or date.today()
    deal.invoice_number = number
    # What was actually invoiced, which may differ from the agreed rate for
    # this one bill. Written on the deal, never back onto the instruction.
    net = data.get('net')
    if net not in (None, ''):
        # On commission_invoiced, not fixed_fee: this is what this bill was
        # for, not a change to the fee the deal was agreed at.
        deal.commission_invoiced = round(float(net), 2)
    # The status is left alone. Billed is the invoice date, not the status, so
    # moving it would say something about where the deal has got to that
    # raising an invoice does not: a deal completes, then it is invoiced, then
    # it is paid, and those are three separate things to record.
    return deal


@app.route('/projects/<int:id>/invoice', methods=['GET'])
@requires('edit')
def invoice_start(id):
    """The invoice creator: check the details, then generate."""
    project = Project.query.get_or_404(id)
    import invoice as inv
    return render_template(
        'projects/invoice.html', project=project,
        values=invoice_defaults(project),
        have_fonts=inv.HAVE_GOTHIC and inv.HAVE_CANDARA)


@app.route('/projects/<int:id>/invoice/preview', methods=['POST'])
@requires('edit')
def invoice_preview(id):
    """The finished invoice, shown in the browser rather than downloaded."""
    Project.query.get_or_404(id)
    import invoice as inv
    data = _invoice_from_form(request.form)
    # A preview shows the number the invoice would carry without using it up,
    # so looking at an invoice never burns one.
    data['reference'] = peek_invoice_number()
    pdf = inv.build_invoice(data)
    from flask import send_file
    return send_file(io.BytesIO(pdf), mimetype='application/pdf',
                     download_name=inv.invoice_filename(data),
                     as_attachment=False)


@app.route('/projects/<int:id>/invoice/download', methods=['POST'])
@requires('edit')
def invoice_download(id):
    """Generate the invoice and hand it over as a PDF."""
    Project.query.get_or_404(id)
    import invoice as inv
    data = _invoice_from_form(request.form)
    gaps = _invoice_missing(data)
    if gaps:
        flash('Nothing was generated. The invoice still needs '
              + ', '.join(gaps) + '. What you typed has been kept.', 'error')
        return redirect(url_for('invoice_start', id=id))
    # Generating the invoice is what creates it, so this is where a number is
    # taken. It is kept whatever happens to the invoice afterwards.
    data['reference'] = allocate_invoice_number()
    db.session.commit()
    pdf = inv.build_invoice(data)
    name = inv.invoice_filename(data)
    audit('export', entity='Project', entity_id=id,
          detail=f'Invoice {data["reference"]} generated')
    from flask import send_file
    return send_file(io.BytesIO(pdf), mimetype='application/pdf',
                     download_name=name, as_attachment=True)


@app.route('/projects/<int:id>/invoice/save', methods=['POST'])
@requires('edit')
def invoice_save(id):
    """Generate the invoice and file it with the project's documents."""
    Project.query.get_or_404(id)
    import invoice as inv
    data = _invoice_from_form(request.form)
    gaps = _invoice_missing(data)
    if gaps:
        flash('Nothing was saved. The invoice still needs '
              + ', '.join(gaps) + '. What you typed has been kept.', 'error')
        return redirect(url_for('invoice_start', id=id))
    data['reference'] = allocate_invoice_number()
    pdf = inv.build_invoice(data)
    name = inv.invoice_filename(data)
    db.session.add(ProjectDocument(
        project_id=id, folder='financial_calculations', document_name=name,
        notes=(f'Invoice {data.get("reference") or ""} generated '
               f'{date.today():%d %b %Y}. '
               f'Amount payable {inv.money(data.get("total") or 0)}.').strip(),
        file_data=pdf, file_mime='application/pdf', file_size=len(pdf)))
    deal = None
    if (request.form.get('record_against_deal') or '').strip():
        deal = _record_invoice_against_transaction(
            Project.query.get(id), data, data['reference'])
    db.session.commit()
    audit('create', entity='Project', entity_id=id,
          detail=f'Invoice {data["reference"]} filed with documents'
                 + (f'; recorded against {deal.reference}' if deal else ''))
    flash(f'Invoice {data["reference"]} filed under Financial & Calculations.'
          + (f' Recorded against {deal.reference}, so it counts towards what '
             'has been billed.' if deal else ''), 'success')
    return redirect(url_for('project_detail', id=id) + '#tab-documents')


@app.route('/projects/<int:id>/particulars', methods=['GET'])
@requires('edit')
def particulars_start(id):
    """Choose a format, choose the photographs, see what is missing."""
    project = Project.query.get_or_404(id)
    listing = (project.project_listings[0]
               if getattr(project, 'project_listings', None) else None)
    photos = sorted(listing.photos, key=lambda p: (p.sort_order or 0, p.id)) \
        if listing else []
    data = particulars_data(project)
    import particulars as pp
    return render_template(
        'projects/particulars.html', project=project, listing=listing,
        photos=photos, data=data,
        rates=rates_summary(project.property),
        floorplans=project_floorplans(project),
        saved_terms=data.get('key_terms_all') or [],
        plan=pp.photo_plan(photos, 4),
        gallery_max=pp.GALLERY_MAX,
        cover_photos=pp.COVER_PHOTOS, detail_photos=pp.DETAIL_PHOTOS,
        gaps=particulars_gaps(data, len(photos)),
        have_font=pp.HAVE_MUSTICA)


class ParticularsError(Exception):
    """Something went wrong making a set of particulars.

    Carries a sentence fit to show somebody, while the detail that is only
    useful for diagnosis goes to the log and not to the browser.
    """

    def __init__(self, message, detail=None):
        super().__init__(message)
        self.message = message
        self.detail = detail


def validate_particulars(pdf, pages):
    """Check the bytes really are the document we meant to produce.

    Cheap, and worth it: a download that turns out to be an HTML error page
    with a .pdf name, or a nought-byte file, wastes somebody's afternoon and
    looks like the CRM losing their work.
    """
    if not pdf:
        raise ParticularsError('The particulars came out empty. Nothing was produced.')
    if not pdf.startswith(b'%PDF-'):
        raise ParticularsError(
            'What was produced is not a PDF, so it has not been offered for '
            'download.', detail=f'first bytes: {pdf[:16]!r}')
    try:
        import pymupdf
    except ImportError:
        return len(pdf)          # nothing further can be checked here
    try:
        doc = pymupdf.open(stream=pdf, filetype='pdf')
        count = doc.page_count
        for page in doc:
            page.get_text()      # every page must open
    except Exception as e:
        raise ParticularsError('The particulars could not be read back after '
                               'being made.', detail=str(e))
    if count != pages:
        raise ParticularsError(
            f'The {pages}-page particulars came out with {count} '
            f'page{"" if count == 1 else "s"}.',
            detail=f'expected {pages}, got {count}')
    return len(pdf)


def _particulars_bytes(project, pages, photo_ids, floorplan_keys=None,
                       term_order=None):
    """Render the document. One path, used by preview and by saving."""
    import particulars as pp
    listing = (project.project_listings[0]
               if getattr(project, 'project_listings', None) else None)
    chosen = []
    if listing:
        by_id = {p.id: p for p in listing.photos}
        seen = set()
        for raw in photo_ids:
            pid = int(raw) if str(raw).isdigit() else None
            # A photograph is never used twice, however the list arrives.
            if pid in by_id and pid not in seen:
                seen.add(pid)
                chosen.append(by_id[pid].file_data)
    data = particulars_data(project)
    if term_order:
        data['key_terms'] = reorder_key_terms(data['key_terms_all'], term_order)
    plans = [f['data'] for f in chosen_floorplans(project, floorplan_keys)]
    try:
        pdf = pp.build(data, chosen, pages, floorplans=plans)
    except Exception as e:
        app.logger.exception('Could not build particulars for project %s',
                             project.id)
        raise ParticularsError('The particulars could not be produced.',
                               detail=str(e))
    validate_particulars(pdf, pages)
    return pdf, pp.filename_for(data['address'], pages)


def reorder_key_terms(saved, wanted):
    """The terms the user chose for this document, in the order they chose.

    Only terms that are actually saved may be used, so nothing can be typed
    into the request that was never entered on the record, and no more than
    the six a set of particulars prints.
    """
    allowed = {t.lower(): t for t in (saved or [])}
    out, seen = [], set()
    for raw in (wanted or []):
        term = allowed.get(str(raw).strip().lower())
        if term and term.lower() not in seen:
            seen.add(term.lower())
            out.append(term)
        if len(out) >= KEY_TERMS_MAX:
            break
    return out or list(saved or [])[:KEY_TERMS_MAX]


@app.route('/projects/<int:id>/particulars/preview', methods=['POST'])
@requires('edit')
def particulars_preview(id):
    """The document itself, for looking at before it is kept."""
    project = Project.query.get_or_404(id)
    pages = 4 if request.form.get('pages') == '4' else 2
    try:
        pdf, name = _particulars_bytes(
            project, pages, request.form.getlist('photo_ids'),
            floorplan_keys=request.form.getlist('floorplan_keys'),
            term_order=request.form.getlist('key_terms'))
    except ParticularsError as e:
        app.logger.error('Particulars preview failed for project %s: %s (%s)',
                         id, e.message, e.detail)
        abort(500, description=e.message)
    except Exception:
        app.logger.exception('Could not build particulars for project %s', id)
        abort(500, description='The particulars could not be produced.')
    from flask import send_file
    return send_file(io.BytesIO(pdf), mimetype='application/pdf',
                     download_name=name, as_attachment=False)


@app.route('/projects/<int:id>/particulars/download', methods=['POST'])
@requires('edit')
def particulars_download(id):
    project = Project.query.get_or_404(id)
    pages = 4 if request.form.get('pages') == '4' else 2
    if pages == 4 and not project_floorplans(project) \
            and not request.form.get('no_floorplan_ok'):
        flash('No floorplan has been uploaded, so page four would be empty. '
              'Upload one, switch to two pages, or tick the box to go ahead '
              'without it.', 'error')
        return redirect(url_for('particulars_start', id=id))
    try:
        pdf, name = _particulars_bytes(
            project, pages, request.form.getlist('photo_ids'),
            floorplan_keys=request.form.getlist('floorplan_keys'),
            term_order=request.form.getlist('key_terms'))
    except ParticularsError as e:
        # The selections are all on the page they came from, so sending them
        # back there loses none of the work.
        app.logger.error('Particulars download failed for project %s: %s (%s)',
                         id, e.message, e.detail)
        flash(f'The download failed. {e.message} Your selections have been kept '
              'so you can try again.', 'error')
        return redirect(url_for('particulars_start', id=id))
    audit('export', entity='Project', entity_id=id,
          detail=f'{pages}-page particulars downloaded ({len(pdf)} bytes)')
    from flask import send_file
    return send_file(io.BytesIO(pdf), mimetype='application/pdf',
                     download_name=name, as_attachment=True)


@app.route('/projects/<int:id>/particulars/save', methods=['POST'])
@requires('edit')
def particulars_save(id):
    """Keep the document against the instruction's brochure.

    An existing brochure is never replaced without being asked: the choice is
    made on the page and carried here, and either way the change is recorded.
    """
    project = Project.query.get_or_404(id)
    listing = (project.project_listings[0]
               if getattr(project, 'project_listings', None) else None)
    if listing is None:
        flash('This instruction has no website listing to attach a brochure to.',
              'error')
        return redirect(url_for('project_detail', id=id))

    pages = 4 if request.form.get('pages') == '4' else 2
    try:
        pdf, name = _particulars_bytes(
            project, pages, request.form.getlist('photo_ids'),
            floorplan_keys=request.form.getlist('floorplan_keys'),
            term_order=request.form.getlist('key_terms'))
    except ParticularsError as e:
        app.logger.error('Particulars save failed for project %s: %s (%s)',
                         id, e.message, e.detail)
        flash(f'Nothing was saved to the brochure. {e.message} Your selections '
              'have been kept so you can try again.', 'error')
        return redirect(url_for('particulars_start', id=id))

    replacing = bool(listing.brochure_filename)
    choice = (request.form.get('existing') or '').strip()
    if replacing and choice not in ('replace', 'keep'):
        flash('Choose whether to replace the current brochure or keep it.', 'error')
        return redirect(url_for('particulars_start', id=id))

    if replacing and choice == 'keep':
        # Both are kept. The brochure on the listing stays the current one, and
        # this new version is filed with the project's documents rather than
        # being handed over as a download and then lost.
        db.session.add(ProjectDocument(
            project_id=id, folder='key_documents',
            document_name=name,
            notes=(f'{pages}-page particulars generated '
                   f'{date.today():%d %b %Y}. Kept alongside the current '
                   f'brochure, which remains {listing.brochure_filename}.'),
            file_data=pdf, file_mime='application/pdf', file_size=len(pdf)))
        db.session.commit()
        audit('create', entity='Project', entity_id=id,
              detail=(f'{pages}-page particulars filed with the documents; '
                      f'{listing.brochure_filename} remains the brochure'))
        flash(f'Both versions kept. {listing.brochure_filename} is still the '
              'brochure; the new particulars are filed under Key Documents.',
              'success')
        return redirect(url_for('project_detail', id=id) + '#tab-documents')

    was = listing.brochure_filename
    listing.brochure_data = pdf
    listing.brochure_filename = name
    listing.brochure_size = len(pdf)
    db.session.commit()
    audit('create', entity='Project', entity_id=id,
          detail=(f'{pages}-page particulars saved as the brochure'
                  + (f', replacing {was}' if was else '')))
    flash('Particulars saved to the brochure.', 'success')
    return redirect(url_for('project_detail', id=id) + '#tab-documents')


@app.route('/projects/<int:id>/tasks/add', methods=['POST'])
def task_add(id):
    project = Project.query.get_or_404(id)
    title = request.form.get('title', '').strip()
    if title:
        due_raw = request.form.get('due_date', '')
        due = datetime.strptime(due_raw, '%Y-%m-%d').date() if due_raw else None
        t = ProjectTask(project_id=id, title=title, due_date=due,
                        # Falls back to whoever is signed in, so a task added
                        # without typing a name is still attributed in the
                        # Notes timeline. The Name field itself is unchanged.
                        created_by=(request.form.get('created_by', '').strip()
                                    or getattr(current_user, 'username', '') or 'Unknown'))
        db.session.add(t)
        db.session.commit()
    return redirect(url_for('project_detail', id=id))


@app.route('/tasks/<int:id>/toggle', methods=['POST'])
def task_toggle(id):
    task = ProjectTask.query.get_or_404(id)
    task.completed = not task.completed
    db.session.commit()
    return redirect(url_for('project_detail', id=task.project_id))


@app.route('/tasks/<int:id>/delete', methods=['POST'])
@requires('delete')
def task_delete(id):
    task = ProjectTask.query.get_or_404(id)
    project_id = task.project_id
    db.session.delete(task)
    db.session.commit()
    return redirect(url_for('project_detail', id=project_id))


# ── Project Notes ────────────────────────────────────────────────────────────

@app.route('/projects/<int:id>/services/add', methods=['POST'])
def service_add(id):
    project = Project.query.get_or_404(id)
    stype = request.form.get('service_type', '').strip()
    if stype:
        def pf(v): return float(v.replace(',','')) if v and v.strip() else None
        s = ProjectService(
            project_id=id,
            service_type=stype,
            status=request.form.get('status', 'Active'),
            fee_earner_id=_fid(request.form.get('fee_earner_id')) or project.fee_earner_id,
            fee_percent=pf(request.form.get('fee_percent','')),
            fee_fixed=pf(request.form.get('fee_fixed','')),
            notes=request.form.get('notes') or None,
        )
        db.session.add(s)
        db.session.commit()
        flash(f'{stype} service added.', 'success')
    return redirect(url_for('project_detail', id=id))


@app.route('/services/<int:id>/edit', methods=['GET', 'POST'])
def service_edit(id):
    s = ProjectService.query.get_or_404(id)
    if request.method == 'POST':
        def pf(v): return float(v.replace(',','')) if v and v.strip() else None
        s.service_type = request.form.get('service_type', s.service_type)
        s.status       = request.form.get('status', 'Active')
        s.fee_earner_id = _fid(request.form.get('fee_earner_id'))
        s.fee_percent  = pf(request.form.get('fee_percent',''))
        s.fee_fixed    = pf(request.form.get('fee_fixed',''))
        s.notes        = request.form.get('notes') or None
        db.session.commit()
        flash('Service updated.', 'success')
        return redirect(url_for('project_detail', id=s.project_id))
    return render_template('projects/service_form.html', s=s)


@app.route('/projects/<int:proj_id>/applicants/register/<int:contact_id>', methods=['POST'])
def applicant_register(proj_id, contact_id):
    existing = ProjectApplicant.query.filter_by(project_id=proj_id, contact_id=contact_id).first()
    if not existing:
        pa = ProjectApplicant(project_id=proj_id, contact_id=contact_id,
                              status='Active Applicant', auto_linked=False)
        db.session.add(pa)
        db.session.commit()
        flash('Applicant registered on this project.', 'success')
    return redirect(url_for('project_detail', id=proj_id))


@app.route('/applicants/<int:id>/status', methods=['POST'])
def applicant_status(id):
    pa = ProjectApplicant.query.get_or_404(id)
    pa.status = request.form.get('status', pa.status)
    pa.notes  = request.form.get('notes', pa.notes)
    db.session.commit()
    return redirect(url_for('project_detail', id=pa.project_id))


@app.route('/applicants/<int:id>/remove', methods=['POST'])
def applicant_remove(id):
    pa = ProjectApplicant.query.get_or_404(id)
    project_id = pa.project_id
    db.session.delete(pa)
    db.session.commit()
    return redirect(url_for('project_detail', id=project_id))


@app.route('/services/<int:id>/delete', methods=['POST'])
def service_delete(id):
    s = ProjectService.query.get_or_404(id)
    project_id = s.project_id
    db.session.delete(s)
    db.session.commit()
    flash('Service removed.', 'info')
    return redirect(url_for('project_detail', id=project_id))


@app.route('/projects/<int:id>/notes/add', methods=['POST'])
def note_add(id):
    project = Project.query.get_or_404(id)
    content = request.form.get('content', '').strip()
    # Who is signed in, rather than asking them to type their own name.
    author = (request.form.get('author', '').strip()
              or getattr(current_user, 'username', '') or 'Unknown')
    if content:
        note = ProjectNote(project_id=id, content=content, author=author)
        db.session.add(note)
        db.session.commit()
        flash('Note added.', 'success')
    return redirect(url_for('project_detail', id=id) + '#tab-overview')


@app.route('/notes/<int:id>/delete', methods=['POST'])
@requires('delete')
def note_delete(id):
    note = ProjectNote.query.get_or_404(id)
    project_id = note.project_id
    db.session.delete(note)
    db.session.commit()
    flash('Note deleted.', 'info')
    return redirect(url_for('project_detail', id=project_id) + '#tab-overview')


# ── Project Photos ────────────────────────────────────────────────────────────

@app.route('/projects/<int:id>/photos/add', methods=['POST'])
def photo_add(id):
    project = Project.query.get_or_404(id)
    url     = request.form.get('url', '').strip()
    caption = request.form.get('caption', '').strip()
    if url:
        photo = ProjectPhoto(project_id=id, url=url, caption=caption or None)
        db.session.add(photo)
        db.session.commit()
        flash('Photo added.', 'success')
    return redirect(url_for('project_detail', id=id))


@app.route('/photos/<int:id>/delete', methods=['POST'])
def photo_delete(id):
    photo = ProjectPhoto.query.get_or_404(id)
    project_id = photo.project_id
    db.session.delete(photo)
    db.session.commit()
    flash('Photo removed.', 'info')
    return redirect(url_for('project_detail', id=project_id))


# ── Property detail API (used by transaction form JS) ────────────────────────

@app.route('/api/property/<int:id>/meta')
def api_property_meta(id):
    p = Property.query.get_or_404(id)
    return jsonify({
        'category':        p.website_category or '',
        'residential_use': p.residential_use or '',
        'property_type':   p.property_type or '',
        'size':            p.size or 0,
    })



# ── Listing Photo upload/delete ───────────────────────────────────────────────

def _listing_media_return(listing):
    """After a media change, go back to where it was being managed. Photos live
    on the Project Overview now, so prefer that; fall back to the standalone
    listing page for a listing with no project."""
    nxt = request.form.get('next') or ''
    if nxt.startswith('/') and not nxt.startswith('//'):
        return nxt
    if listing.project_id:
        return url_for('project_detail', id=listing.project_id)
    return url_for('listing_edit', id=listing.id) + '#media'



# ── Upload validation ────────────────────────────────────────────────────────
# Uploaded files are served back from this same origin, so what a file *claims*
# to be is never trusted: images are decoded before being accepted, PDFs are
# checked for the PDF magic bytes, and filenames are stripped of any path.

ALLOWED_IMAGE_MIMES = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}
MAX_UPLOAD_BYTES = 30 * 1024 * 1024


def _clean_filename(name, fallback):
    from werkzeug.utils import secure_filename
    cleaned = secure_filename(name or '')
    return cleaned[:180] or fallback


def _read_image_upload(f):
    """Return (data, mime, filename) for a genuine image, or (None, reason)."""
    import io
    data = f.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        return None, 'is larger than 30 MB'
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.verify()                      # decodes headers; raises on anything else
        fmt = (im.format or '').lower()
    except Exception:
        return None, 'is not a readable image'
    mime = {'jpeg': 'image/jpeg', 'png': 'image/png',
            'webp': 'image/webp', 'gif': 'image/gif'}.get(fmt)
    if mime not in ALLOWED_IMAGE_MIMES:
        return None, 'is not a JPG, PNG, WEBP or GIF'
    return (data, mime, _clean_filename(f.filename, f'photo.{fmt}')), None


def _read_pdf_upload(f, fallback='document.pdf'):
    """Return (data, filename) for a genuine PDF, or (None, reason)."""
    data = f.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        return None, 'is larger than 30 MB'
    if not data.startswith(b'%PDF-'):
        return None, 'is not a PDF'
    return (data, _clean_filename(f.filename, fallback)), None


@app.route('/listings/<int:id>/photos/upload', methods=['POST'])
def listing_photo_upload(id):
    listing = Listing.query.get_or_404(id)
    files = request.files.getlist('photos')
    count, rejected = 0, []
    for f in files:
        if not (f and f.filename):
            continue
        ok, why = _read_image_upload(f)
        if not ok:
            rejected.append(f'{f.filename} {why}')
            continue
        data, mime, name = ok
        ph = ListingPhoto(
            listing_id=id,
            file_data=data,
            filename=name,
            file_mime=mime,
            file_size=len(data),
            sort_order=len(listing.photos) + count,
        )
        db.session.add(ph)
        count += 1
    db.session.commit()
    if count:
        flash(f'{count} photo(s) uploaded.', 'success')
    for why in rejected:
        flash(f'Not uploaded — {why}.', 'warning')
    return redirect(_listing_media_return(listing))


@app.route('/listing-photos/<int:id>/delete', methods=['POST'])
@requires('delete')
def listing_photo_delete(id):
    ph = ListingPhoto.query.get_or_404(id)
    listing = ph.listing
    db.session.delete(ph)
    db.session.commit()
    return redirect(_listing_media_return(listing))


@app.route('/listings/<int:id>/photos/order', methods=['POST'])
def listing_photos_order(id):
    """Store the order the photos were dragged into.

    The first photo leads the listing everywhere it is marketed — the website,
    the Zoopla feed and the CRM gallery all read this same sort_order, so there
    is one ordering rather than one per channel.
    """
    listing = Listing.query.get_or_404(id)
    raw = (request.form.get('order') or '').strip()
    wanted = [int(x) for x in raw.split(',') if x.strip().isdigit()]
    by_id = {p.id: p for p in listing.photos}
    position = 0
    for pid in wanted:                       # dragged order first
        if pid in by_id:
            by_id.pop(pid).sort_order = position
            position += 1
    for leftover in by_id.values():          # anything not sent keeps its place at the end
        leftover.sort_order = position
        position += 1
    db.session.commit()
    if request.headers.get('X-Requested-With') == 'fetch':
        return jsonify({'ok': True, 'count': position})
    flash('Photo order saved.', 'success')
    return _back_to('project_detail', id=listing.project_id)


@app.route('/listing-photos/<int:id>/reorder', methods=['POST'])
def listing_photo_reorder(id):
    """Reorder a listing's photos. The first photo (lowest sort_order) is the
    cover shown on the website. action = 'cover' | 'left' | 'right'."""
    ph = ListingPhoto.query.get_or_404(id)
    listing = ph.listing
    action = request.form.get('action')
    photos = list(listing.photos)                 # already ordered by sort_order
    idx = next((i for i, p in enumerate(photos) if p.id == ph.id), None)
    if idx is not None:
        if action == 'cover':
            photos.insert(0, photos.pop(idx))
        elif action == 'left' and idx > 0:
            photos[idx - 1], photos[idx] = photos[idx], photos[idx - 1]
        elif action == 'right' and idx < len(photos) - 1:
            photos[idx + 1], photos[idx] = photos[idx], photos[idx + 1]
        for i, p in enumerate(photos):            # renumber so order is always clean
            p.sort_order = i
        db.session.commit()
    return redirect(_listing_media_return(listing))


# Small in-process cache of resized thumbnails, keyed by (photo_id, width).
# A photo blob for an id never changes, so entries never go stale. Cleared
# wholesale when it grows past the cap (simple + good enough for one worker).
_THUMB_CACHE = {}
_THUMB_CACHE_MAX = 300


@app.route('/listing-photos/<int:id>/image')
def listing_photo_image(id):
    from flask import send_file
    import io
    w = request.args.get('w', type=int)
    # Load only the columns we need; blobs are big so avoid selecting extras.
    ph = ListingPhoto.query.get_or_404(id)
    data = ph.file_data
    mime = ph.file_mime or 'image/jpeg'

    if w and 32 <= w <= 2000:
        key = (id, w)
        cached = _THUMB_CACHE.get(key)
        if cached is not None:
            mime, data = cached
        else:
            try:
                from PIL import Image
                im = Image.open(io.BytesIO(ph.file_data))
                if im.mode not in ('RGB', 'L'):
                    im = im.convert('RGB')
                im.thumbnail((w, w * 10), Image.LANCZOS)   # cap width, keep aspect
                buf = io.BytesIO()
                im.save(buf, format='JPEG', quality=78, optimize=True, progressive=True)
                data, mime = buf.getvalue(), 'image/jpeg'
                if len(_THUMB_CACHE) >= _THUMB_CACHE_MAX:
                    _THUMB_CACHE.clear()
                _THUMB_CACHE[key] = (mime, data)
            except Exception:
                data, mime = ph.file_data, (ph.file_mime or 'image/jpeg')

    resp = send_file(io.BytesIO(data), mimetype=mime)
    # A photo for a given id (and width) is immutable — let the browser and any
    # CDN cache it for a year so repeat visits are instant. Timing-Allow-Origin
    # lets the public site read image timing/size for its own diagnostics.
    resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    resp.headers['Timing-Allow-Origin'] = '*'
    return resp


def _listing_media_back(id):
    """Return to wherever a brochure/floor-plan form was submitted from — the
    project's Website Listing tab or the standalone listing edit page."""
    nxt = request.form.get('next') or request.args.get('next')
    if nxt and nxt.startswith('/') and not nxt.startswith('//'):
        return redirect(nxt)
    return redirect(url_for('listing_edit', id=id) + '#media')


@app.route('/listings/<int:id>/brochure/upload', methods=['POST'])
def listing_brochure_upload(id):
    listing = Listing.query.get_or_404(id)
    f = request.files.get('brochure')
    if f and f.filename:
        ok, why = _read_pdf_upload(f, 'brochure.pdf')
        if not ok:
            flash(f'Brochure not uploaded — the file {why}.', 'warning')
            return _listing_media_back(id)
        listing.brochure_data, listing.brochure_filename = ok
        listing.brochure_size = len(listing.brochure_data)
        db.session.commit()
        flash('Brochure uploaded.', 'success')
    return _listing_media_back(id)


@app.route('/listings/<int:id>/brochure/delete', methods=['POST'])
@requires('delete')
def listing_brochure_delete(id):
    listing = Listing.query.get_or_404(id)
    listing.brochure_data = listing.brochure_filename = listing.brochure_size = None
    db.session.commit()
    flash('Brochure removed.', 'info')
    return _listing_media_back(id)


@app.route('/listings/<int:id>/brochure/download')
def listing_brochure_download(id):
    from flask import send_file
    import io
    listing = Listing.query.get_or_404(id)
    if not listing.brochure_data:
        flash('No brochure uploaded.', 'warning')
        return redirect(url_for('listing_edit', id=id))
    # ?inline=1 opens it in the browser (the View button); otherwise download,
    # the same as the EPC.
    inline = request.args.get('inline') == '1'
    return send_file(io.BytesIO(listing.brochure_data),
                     mimetype='application/pdf', as_attachment=not inline,
                     download_name=listing.brochure_filename or 'brochure.pdf')


# ── Publishing ───────────────────────────────────────────────────────────────
# The listing record is the single source of truth: publishing sets a flag on
# it rather than copying the property anywhere. The website reads /api/listings
# (website_listed) and the Zoopla feed reads zoopla_listed.

PUBLISH_TARGETS = {
    'website': ('website_listed', 'website_published_at', 'the website'),
    'zoopla':  ('zoopla_listed',  'zoopla_published_at',  'the Zoopla feed'),
}


def listing_publish_state(listing):
    """What is live, and whether it matches what is on screen."""
    state = {}
    for target, (flag, stamp, _label) in PUBLISH_TARGETS.items():
        live = bool(getattr(listing, flag, False))
        published_at = getattr(listing, stamp, None)
        changed = bool(live and published_at and listing.updated_at
                       and listing.updated_at > published_at)
        state[target] = {'live': live, 'at': published_at, 'stale': changed}
    return state


@app.route('/listings/<int:id>/publish', methods=['POST'])
@requires('publish')
@requires('publish')
def listing_publish(id):
    listing = Listing.query.get_or_404(id)
    target = (request.form.get('target') or request.args.get('target') or '').lower()
    live = (request.form.get('live') or request.args.get('live')) == '1'
    if target not in PUBLISH_TARGETS:
        flash('Unknown publishing target.', 'warning')
        return _back_to('project_detail', id=listing.project_id)
    flag, stamp, label = PUBLISH_TARGETS[target]
    setattr(listing, flag, live)
    setattr(listing, stamp, datetime.utcnow() if live else None)
    db.session.commit()
    audit('publish' if live else 'unpublish', entity='Listing', entity_id=listing.id, detail=target)
    flash(f"{'Published to' if live else 'Removed from'} {label}.", 'success')
    return _back_to('project_detail', id=listing.project_id)


@app.route('/listings/<int:id>/epc/upload', methods=['POST'])
def listing_epc_upload(id):
    listing = Listing.query.get_or_404(id)
    f = request.files.get('epc')
    if f and f.filename:
        # Uploading again simply replaces what is there — same as the brochure.
        ok, why = _read_pdf_upload(f, 'epc.pdf')
        if not ok:
            flash(f'EPC not uploaded — the file {why}.', 'warning')
            return _listing_media_back(id)
        listing.epc_data, listing.epc_filename = ok
        listing.epc_size = len(listing.epc_data)
        db.session.commit()
        flash('EPC uploaded.', 'success')
    return _listing_media_back(id)


@app.route('/listings/<int:id>/epc/delete', methods=['POST'])
@requires('delete')
def listing_epc_delete(id):
    listing = Listing.query.get_or_404(id)
    listing.epc_data = listing.epc_filename = listing.epc_size = None
    db.session.commit()
    flash('EPC removed.', 'info')
    return _listing_media_back(id)


@app.route('/listings/<int:id>/epc/download')
def listing_epc_download(id):
    from flask import send_file
    import io
    listing = Listing.query.get_or_404(id)
    if not listing.epc_data:
        flash('No EPC uploaded.', 'warning')
        return redirect(url_for('listing_edit', id=id))
    # ?inline=1 opens it in the browser (the View button); otherwise download.
    inline = request.args.get('inline') == '1'
    return send_file(io.BytesIO(listing.epc_data),
                     mimetype='application/pdf', as_attachment=not inline,
                     download_name=listing.epc_filename or 'epc.pdf')


@app.route('/listings/<int:id>/floorplan/upload', methods=['POST'])
def listing_floorplan_upload(id):
    listing = Listing.query.get_or_404(id)
    f = request.files.get('floor_plan')
    if f and f.filename:
        # A floor plan may be a PDF or an image.
        ok, why = _read_pdf_upload(f, 'floorplan.pdf')
        if not ok:
            f.stream.seek(0)
            img_ok, img_why = _read_image_upload(f)
            if not img_ok:
                flash(f'Floor plan not uploaded — the file {why} and {img_why}.', 'warning')
                return _listing_media_back(id)
            data, _mime, name = img_ok
            ok = (data, name)
        listing.floor_plan_data, listing.floor_plan_filename = ok
        listing.floor_plan_size = len(listing.floor_plan_data)
        db.session.commit()
        flash('Floor plan uploaded.', 'success')
    return _listing_media_back(id)


@app.route('/listings/<int:id>/floorplan/delete', methods=['POST'])
@requires('delete')
def listing_floorplan_delete(id):
    listing = Listing.query.get_or_404(id)
    listing.floor_plan_data = listing.floor_plan_filename = listing.floor_plan_size = None
    db.session.commit()
    return _listing_media_back(id)


@app.route('/listings/<int:id>/floorplan/download')
def listing_floorplan_download(id):
    from flask import send_file
    import io, mimetypes
    listing = Listing.query.get_or_404(id)
    if not listing.floor_plan_data:
        flash('No floor plan uploaded.', 'warning')
        return redirect(url_for('listing_edit', id=id))
    name = listing.floor_plan_filename or 'floor-plan.pdf'
    mime = mimetypes.guess_type(name)[0] or 'application/octet-stream'
    inline = request.args.get('inline') == '1'
    return send_file(io.BytesIO(listing.floor_plan_data),
                     mimetype=mime, as_attachment=not inline, download_name=name)

# ── Enquiry pipeline ─────────────────────────────────────────────────────────

def _set_enquiry_stage(enq, stage, author=None, note=None, occurred_on=None):
    """Move an enquiry to a stage and record the step."""
    if stage not in ENQUIRY_ALL_STAGES or stage == enq.stage:
        return False
    event = EnquiryStageEvent(
        enquiry_id=enq.id, stage=stage, from_stage=enq.stage,
        occurred_on=occurred_on or date.today(),
        author=(author or '').strip() or None,
        note=(note or '').strip() or None,
    )
    enq.stage = stage
    enq.stage_changed_on = event.occurred_on
    # Reaching the end, or falling out of the pipeline, closes the enquiry.
    if stage == 'Heads of Terms Signed':
        enq.status = 'Won'
    elif stage in ENQUIRY_STAGES_CLOSED:
        enq.status = 'Lost'
    elif enq.status in ('Won', 'Lost'):
        enq.status = 'Open'
    db.session.add(event)
    return True


@app.route('/enquiries/<int:id>/stage', methods=['POST'])
def enquiry_set_stage(id):
    enq = Enquiry.query.get_or_404(id)
    stage = (request.form.get('stage') or '').strip()
    if stage == '__next__':
        stage = next_enquiry_stage(enq.stage) or ''
    occurred = None
    raw = (request.form.get('occurred_on') or '').strip()
    if raw:
        try:
            occurred = datetime.strptime(raw, '%Y-%m-%d').date()
        except ValueError:
            occurred = None
    if _set_enquiry_stage(enq, stage, request.form.get('author'),
                          request.form.get('note'), occurred):
        enq.last_contact_date = enq.stage_changed_on
        db.session.commit()
        flash(f'Enquiry moved to “{stage}”.', 'success')
    else:
        flash('No change made to the enquiry stage.', 'info')
    return redirect(request.referrer or url_for('enquiry_detail', id=id))


# ── Enquiry schedule (client report) ─────────────────────────────────────────

def _half_month_period(today=None):
    """The current reporting fortnight: the 1st–15th, or the 16th–month end.

    Schedules go out twice a month, so this is the period a schedule generated
    today would normally cover.
    """
    import calendar
    today = today or date.today()
    if today.day <= 15:
        return date(today.year, today.month, 1), date(today.year, today.month, 15)
    last = calendar.monthrange(today.year, today.month)[1]
    return date(today.year, today.month, 16), date(today.year, today.month, last)


def _previous_half_month(today=None):
    start, _ = _half_month_period(today)
    end = start - timedelta(days=1)
    return _half_month_period(end)


def _enquiry_date(e):
    """The date an enquiry came in — received_date if set, else when recorded."""
    return e.received_date or (e.created_at.date() if e.created_at else None)


def _project_enquiries(project):
    """Every enquiry for an instruction, whether linked by project or property.

    Website and portal enquiries can land either way, so both are collected and
    deduplicated — the same rule the project page uses on screen.
    """
    seen, items = set(), []
    for e in (project.enquiries or []):
        if e.id not in seen:
            seen.add(e.id); items.append(e)
    if project.property:
        for e in (project.property.enquiries or []):
            if e.id not in seen:
                seen.add(e.id); items.append(e)
    return items


@app.route('/projects/<int:id>/enquiry-schedule')
@requires('export')
@requires('export')
def project_enquiry_schedule(id):
    """A client-facing schedule of enquiries received on one instruction."""
    project = Project.query.get_or_404(id)

    def parse(param):
        raw = (request.args.get(param) or '').strip()
        try:
            return datetime.strptime(raw, '%Y-%m-%d').date()
        except ValueError:
            return None

    preset = request.args.get('preset', '')
    today = date.today()
    if preset == 'previous':
        start, end = _previous_half_month()
    elif preset == 'month':
        start, end = date(today.year, today.month, 1), today
    elif preset == 'two-months':
        start, end = today - timedelta(days=61), today
    elif preset == 'six-months':
        start, end = today - timedelta(days=182), today
    elif preset == 'all':
        start, end = None, None
    else:
        start, end = parse('from'), parse('to')
        if not start and not end and preset != 'custom':
            start, end = _half_month_period()      # default: this fortnight

    rows = []
    for e in _project_enquiries(project):
        on = _enquiry_date(e)
        if start and (not on or on < start):
            continue
        if end and (not on or on > end):
            continue
        rows.append({'enquiry': e, 'on': on})
    rows.sort(key=lambda r: (r['on'] or date.min), reverse=True)

    by_source, by_stage = {}, {}
    for r in rows:
        src = r['enquiry'].source or 'Direct'
        stg = r['enquiry'].stage or 'Enquiry Received'
        by_source[src] = by_source.get(src, 0) + 1
        by_stage[stg] = by_stage.get(stg, 0) + 1

    return render_template(
        'reports/enquiry_schedule.html',
        project=project, rows=rows, start=start, end=end, preset=preset,
        by_source=sorted(by_source.items(), key=lambda kv: -kv[1]),
        by_stage=sorted(by_stage.items(), key=lambda kv: -kv[1]),
        generated_on=today,
        total_all_time=len(_project_enquiries(project)),
    )


# ── Website → DB: inbound enquiry webhook ────────────────────────────────────

# Submissions per address per hour on the public enquiry endpoint.
_ENQUIRY_HITS = {}
ENQUIRY_RATE_LIMIT = 12

def match_property_from_text(ref):
    """Find the Property a free-text reference points at.

    Used by the website enquiry form ("Title — Address, POSTCODE") and by portal
    lead emails, whose property line is similar but not identical. Postcode is
    tried first because it is the only part that is reliably exact.
    """
    ref = (ref or '').strip()
    if not ref:
        return None
    pc = re.search(r'[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}', ref.upper())
    if pc:
        prop = Property.query.filter(Property.postcode.ilike(pc.group(0))).first()
        if prop:
            return prop
    tail = ref.split('—')[-1].strip()
    if tail:
        prop = Property.query.filter(Property.address.ilike(f'%{tail[:40]}%')).first()
        if prop:
            return prop
    return Property.query.filter(Property.address.ilike(f'%{ref[:40]}%')).first()


# ── Matching an enquiry to its unit ──────────────────────────────────────────
# A unit is an instruction (one listing each), and the CRM knows it by the
# instruction's project_ref. Enquiries reach us carrying that unit in one of
# three forms, all pointing at the same record — no form is a new reference:
#   CR-L004 / CR-S012   the instruction's own reference (project_ref)
#   CR-45               the reference sent to Zoopla (AGENT_REF = CR-<listing id>)
#   cr-lst-45           the listing id the website uses in its pages and links
# The instruction reference always has a series letter and the portal one never
# does, so the two cannot be mistaken for each other.
_UNIT_REF_SITE    = re.compile(r'\bcr-lst-(\d+)\b', re.I)
_UNIT_REF_PROJECT = re.compile(r'\bCR-?(MA|L|S|P|A)-?(\d{1,6})\b', re.I)
_UNIT_REF_FEED    = re.compile(r'\bCR-(\d+)\b', re.I)


def _unit_for_listing_id(listing_id):
    listing = Listing.query.get(listing_id)
    return listing.project if listing is not None else None


def resolve_unit_reference(*texts):
    """The instruction (unit) a property reference names, and the text matched.

    Every text is searched for any of the three forms above. Returns
    (project, matched_text), or (None, None) when nothing resolves — a
    reference that names no unit we hold is treated as no reference at all.
    """
    for text in texts:
        if not text:
            continue
        for m in _UNIT_REF_SITE.finditer(text):
            proj = _unit_for_listing_id(int(m.group(1)))
            if proj is not None:
                return proj, m.group(0)
        for m in _UNIT_REF_PROJECT.finditer(text):
            ref = format_project_ref(
                next(k for k, v in PROJECT_REF_SERIES.items()
                     if v == m.group(1).upper()),
                int(m.group(2)))
            proj = Project.query.filter(
                db.func.upper(Project.project_ref) == ref.upper()).first()
            if proj is not None:
                return proj, proj.project_ref
        for m in _UNIT_REF_FEED.finditer(text):
            proj = _unit_for_listing_id(int(m.group(1)))
            if proj is not None:
                return proj, m.group(0)
    return None, None


def sole_unit_for(prop, transaction=None):
    """The one instruction on a property an enquiry can only be about.

    Used when an enquiry names a building but no unit. If the building has a
    single live instruction, or the enquiry's let/sale side leaves only one,
    that is the unit. If there is still a choice it returns None, so the
    enquiry is flagged for somebody to assign rather than filed against a
    neighbouring unit on a guess.
    """
    if prop is None:
        return None
    candidates = Project.query.filter_by(property_id=prop.id).all()
    active = [p for p in candidates if (p.status or '') == 'Active']
    if active:
        candidates = active
    wanted = {'let': 'tenant', 'sale': 'buyer'}.get(
        (transaction or '').strip().lower())
    if wanted:
        side = [p for p in candidates
                if instruction_side(p.instruction_type) == wanted]
        if side:
            candidates = side
    return candidates[0] if len(candidates) == 1 else None


def _website_project(prop, transaction):
    """The instruction a website enquiry naming only a building is about.

    A property can carry more than one — the same unit offered both To Let and
    For Sale, a past instruction alongside a live one, or several units in one
    building. The side the enquirer was looking at and the live instruction
    narrow it down; if that still leaves a choice, nothing is guessed and the
    enquiry is flagged for the unit to be assigned. Without the narrowing, an
    enquiry on a unit For Sale could be filed against the letting instruction;
    without the refusal to guess, an enquiry on Unit 11 could land on Unit 30.
    """
    return sole_unit_for(prop, transaction)


@app.route('/api/enquiry', methods=['POST', 'OPTIONS'])
def api_enquiry():
    if request.method == 'OPTIONS':
        return '', 204

    data = request.get_json(force=True, silent=True) or request.form.to_dict()

    # This endpoint is open to the internet so the website can post to it.
    # Cap how often one address may submit, so nobody can flood the CRM with
    # junk contacts and enquiries.
    key = _login_key()
    now = datetime.utcnow()
    recent = [t for t in _ENQUIRY_HITS.get(key, []) if now - t < timedelta(hours=1)]
    if len(recent) >= ENQUIRY_RATE_LIMIT:
        return jsonify({'ok': False, 'error': 'Too many enquiries — please call us on 020 7349 6666.'}), 429
    recent.append(now)
    _ENQUIRY_HITS[key] = recent
    if len(_ENQUIRY_HITS) > 5000:                     # keep the dict bounded
        for k in [k for k, v in _ENQUIRY_HITS.items() if not v or now - v[-1] > timedelta(hours=2)]:
            _ENQUIRY_HITS.pop(k, None)

    # Honeypot: a field real people never see and never fill in.
    if (data.get('company_website') or '').strip():
        return jsonify({'ok': True}), 200

    raw_name     = (data.get('from_name')   or '').strip()
    email        = (data.get('from_email')  or '').strip() or None
    phone        = (data.get('phone')       or '').strip() or None
    interest     = (data.get('interest')    or 'General Enquiry').strip()
    message      = (data.get('message')     or '').strip()
    property_ref = (data.get('property')    or '').strip()
    transaction  = (data.get('transaction') or '').strip().lower()  # 'sale' or 'let'
    category     = (data.get('category')    or '').strip().lower()  # 'commercial' or 'residential'

    # An enquiry from nobody, about nothing, is not an enquiry. Without this
    # an empty POST created a blank record with no contact attached, which is
    # both useless and a way for anyone to fill the register with noise.
    # The rejection is deliberately quiet about what was wrong, so it cannot be
    # used to probe the shape of the API.
    if not raw_name and not email:
        app.logger.info('Enquiry rejected: no name and no email from %s',
                        _login_key())
        return jsonify({'ok': False,
                        'error': 'Please give your name and email address.'}), 400
    if not (message or property_ref or interest.lower() != 'general enquiry'):
        app.logger.info('Enquiry rejected: nothing asked from %s', _login_key())
        return jsonify({'ok': False,
                        'error': 'Please tell us what you are enquiring about.'}), 400

    # The unit's reference, where the page sent one (the website's listing id,
    # e.g. cr-lst-45), or one found in what the enquirer was sent from.
    unit_ref     = (data.get('ref') or data.get('listing') or '').strip()

    # Which unit, and so which property. Done before the enquiry is
    # classified, because what the enquiry is about decides what it is: an
    # enquiry on a To Let unit is a tenant whatever the form said. A reference
    # names the exact unit; only without one is the building matched from the
    # address, and then a unit is chosen only where there is no choice.
    proj, matched_ref = resolve_unit_reference(unit_ref, property_ref)
    if proj is not None:
        prop = proj.property
    else:
        prop = match_property_from_text(property_ref) if property_ref else None
        proj = _website_project(prop, transaction)

    enquiry_type, contact_type = classify_website_enquiry(
        interest=interest, transaction=transaction,
        instruction=proj.instruction_type if proj else None,
        message=message)

    # Split full name
    parts      = raw_name.split(' ', 1)
    first_name = parts[0] or 'Unknown'
    last_name  = parts[1] if len(parts) > 1 else '.'

    # Find existing contact by email, or create new one
    contact = None
    if email:
        contact = Contact.query.filter_by(email=email).first()
    if not contact and raw_name:
        contact = Contact(
            first_name=first_name, last_name=last_name,
            email=email, phone=phone,
            contact_type=contact_type,
        )
        db.session.add(contact)
        db.session.flush()
    elif contact:
        # Update phone if missing. A type is only ever filled in or made more
        # specific: somebody already on the book as a Landlord is not turned
        # into a Tenant because they asked about a shop to rent. What they are
        # to us is a judgement somebody has already made.
        if phone and not contact.phone:
            contact.phone = phone
        if contact_type and (contact.contact_type or '').strip() in (
                '', 'Enquiry', 'Prospect', 'Other', 'Prospective Tenant',
                'Prospective Buyer'):
            contact.contact_type = contact_type

    subject = f"Website — {interest}"
    if property_ref:
        subject = f"Viewing request — {property_ref[:80]}"

    # Portals and website forms re-post the same lead when someone double-clicks
    # or a sync runs twice. The same person, about the same property, on the
    # same day is treated as the enquiry already on file.
    if contact:
        already = (Enquiry.query
                   .filter_by(contact_id=contact.id,
                              property_id=prop.id if prop else None,
                              received_date=date.today())
                   .first())
        if already:
            db.session.commit()          # keep any contact details picked up above
            return jsonify({'ok': True, 'enquiry_id': already.id, 'duplicate': True}), 200

    enq = Enquiry(
        subject=subject,
        enquiry_type=enquiry_type,
        status='Open',
        source='Website',
        # A lead off the website belongs to somebody the moment it lands, the
        # same as one taken over the telephone. With one fee earner in the
        # office that is settled; with more it is left for the office to
        # assign, because nobody should be given work by a web form.
        fee_earner_id=(default_fee_earner().id
                       if default_fee_earner() is not None else None),
        contact_id=contact.id if contact else None,
        property_id=prop.id if prop else None,
        project_id=proj.id if proj else None,
        notes=message or None,
        received_date=date.today(),
        property_ref_received=((matched_ref or unit_ref or property_ref)[:255]
                               or None),
    )
    db.session.add(enq)

    # What the property says about what they are looking for. Somebody asking
    # about a shop at £1,500 a month is looking for a shop at about £1,500 a
    # month, and every one of these fields used to be left empty for the
    # office to type back in from the property the enquiry was already linked
    # to. The matcher reads them, so an applicant with none of them set
    # matched nothing at all.
    #
    # Only on the applicant side. A landlord enquiring about their own
    # building is not looking for one like it, and giving them a budget would
    # put them into somebody else's matching.
    derived, derived_why = [], {}
    if contact_type in LOOKING_FOR:
        derived, derived_why = apply_profile_from_property(enq, prop, proj)

    # The record says what they are at the top; the roles underneath are what
    # the rest of the CRM reads. A lead that names somebody a Tenant gives
    # them the Tenant role too, rather than leaving the two disagreeing.
    if contact is not None and contact_type:
        sync_type_to_role(contact)
    db.session.commit()

    # An applicant is somebody looking at the property. A landlord or a seller
    # enquiring about their own is not one, and putting them on the applicant
    # list would have them chased as though they were.
    applicant_side = contact_type in LOOKING_FOR

    # Auto-link contact to matching active projects
    linked_projects = []
    if contact and applicant_side:
        # The requirements go onto the PERSON before anything is matched.
        # auto_link_contact_to_projects returns nothing at all unless
        # req_category is set, and match_contacts_to_property only looks at
        # contacts that have one — so a website lead used to be registered
        # against the one property it named and matched against nothing else
        # in the book, however well it fitted.
        carried, carried_why = register_applicant_from_enquiry(enq, contact)[1:]
        if carried:
            db.session.commit()
            note = profile_note(prop, carried, carried_why)
            if note:
                audit('edit', entity='Contact', entity_id=contact.id, detail=note)

        linked_projects = auto_link_contact_to_projects(contact)
        # Also directly link to the specific project if known
        if proj and contact:
            existing = ProjectApplicant.query.filter_by(
                project_id=proj.id, contact_id=contact.id).first()
            if not existing:
                pa = ProjectApplicant(
                    project_id=proj.id, contact_id=contact.id,
                    status='Active Applicant', auto_linked=True,
                    notes=f'Enquired via website: {subject}',
                )
                db.session.add(pa)
        db.session.commit()

    return jsonify({
        'ok': True,
        'enquiry_id': enq.id,
        'contact_id': contact.id if contact else None,
        'contact_type': contact_type,
        'auto_linked_projects': len(linked_projects),
    })


# ── Listing CRUD (managed from Project page) ─────────────────────────────────

def _save_listing_from_form(form, l):
    def pf(v): return float(v.replace(',','')) if v and v.strip() else None
    def pi(v): return int(v) if v and str(v).strip() else None
    # Only overwrite a field the form actually submitted. The big create form
    # disables the inactive category's inputs on submit, so a save there used to
    # blank out every field it wasn't showing — this is why listings "lost" info.
    # `website_listed`/`featured` stay unconditional so they can still be unticked.
    def setf(attr, key, conv=None):
        if key in form:
            v = form.get(key)
            setattr(l, attr, conv(v) if conv else (v or None))
    def clean_area(v):
        v = (v or '').strip()
        if not v:
            return None
        prop_for_area = Property.query.get(l.property_id) if l.property_id else None
        pc = (prop_for_area.postcode if prop_for_area else '').strip()
        if pc:
            v = re.sub(r'\s*,?\s*' + re.escape(pc) + r'\s*$', '', v, flags=re.IGNORECASE).strip()
            if v.lower() == pc.lower():
                v = ''
        return v or None
    # An unticked box sends nothing, so a switch cannot be presence-guarded on
    # its own name — a save that meant to turn it off looks exactly like a save
    # that never mentioned it. Pairing it with a hidden field of the same name
    # does not work either: two fields of one name are read first-wins, so the
    # hidden one would always win and the box could never be ticked.
    #
    # So the form says once, in its own field, that it owns these switches.
    # A form that carries the marker sets all three; a save that does not
    # mention them leaves them exactly as they are.
    if '_listing_switches' in form:
        l.website_listed = _fbool(form.get('website_listed'))
        l.zoopla_listed = _fbool(form.get('zoopla_listed'))
        l.featured = _fbool(form.get('featured'))
    if 'listing_status' in form:
        # A transaction on this instruction decides availability, so a status
        # arriving from the form is not written over it. Without this, opening
        # a listing and saving it — changing nothing — would put the stored
        # field back to whatever the page happened to show, and the two would
        # be out of step again the moment the deal ended.
        #
        # The stored value is what a listing falls back to when it has no deal,
        # so it is still worth keeping accurate; it is simply not the form's to
        # change while a deal is running.
        if not l.status_is_derived:
            l.listing_status = form.get('listing_status') or 'available'

    if 'website_category' in form:
        l.website_category = form.get('website_category') or None
    setf('use_class', 'use_class')
    setf('area', 'area', clean_area)
    setf('listing_price', 'listing_price', pf)
    if 'listing_price_unit' in form:
        l.listing_price_unit = form.get('listing_price_unit') or 'poa'
    setf('price_display', 'price_display')
    setf('size', 'size', pf)
    setf('min_size', 'min_size', pf)   # "Size from" — quoted range low end
    setf('max_size', 'max_size', pf)   # "Size to"   — quoted range high end
    # Residential measurement is always GIA; commercial picks the basis.
    if l.website_category == 'residential':
        l.measurement_type = 'GIA'
    else:
        setf('measurement_type', 'measurement_type')
    setf('beds', 'beds', pi)
    setf('baths', 'baths', pi)
    setf('lat', 'lat', pf)
    setf('lng', 'lng', pf)
    setf('photo_id', 'photo_id')
    setf('strapline', 'strapline')    # Headline: particulars and Zoopla summary
    setf('blurb', 'blurb')            # Description (shown on website)
    # ── Website listing criteria (the four listing types) ──
    setf('residential_use', 'residential_use')
    if 'key_terms' in form:
        # Stored one term to a line whatever separators were typed, so the
        # particulars, the website and Zoopla all read the same list.
        l.key_terms = key_terms_text(form.get('key_terms')) or None
    setf('location_description', 'location_description')
    setf('initial_yield', 'initial_yield', pf)
    setf('investment_vacant', 'investment_vacant')
    setf('tenure', 'tenure')
    setf('lease_years_remaining', 'lease_years_remaining', pi)
    # Sale vs let. The inline form sends an explicit `transaction` toggle (let/sale)
    # and sets listing_price_unit to match. The big form has no toggle — derive it
    # from the price basis and reconcile its separate sale_price input.
    transaction = form.get('transaction')
    if transaction in ('let', 'sale'):
        l.set_as_for_sale = (transaction == 'sale')
        l.set_as_to_let   = (transaction == 'let')
    else:
        l.set_as_for_sale = (l.listing_price_unit == 'sale')
        l.set_as_to_let   = (l.listing_price_unit in ('pa', 'pcm'))
        if l.website_category == 'commercial':
            setf('sale_price', 'sale_price', pf)
            l.set_as_for_sale = bool(form.get('set_as_for_sale'))
            l.set_as_to_let   = bool(form.get('set_as_to_let'))
            # A commercial unit is often offered both ways. The rent lives in
            # listing_price and the sale price in sale_price; mirroring the
            # sale price over the top used to destroy the rent, which was
            # recorded nowhere else. It is only mirrored when the unit is for
            # sale alone.
            sale_only = l.set_as_for_sale and not l.set_as_to_let
            if sale_only and l.sale_price:
                l.listing_price      = l.sale_price
                l.listing_price_unit = 'sale'
            elif l.listing_price:
                l.listing_price_unit = 'pa'    # commercial rent quoted per annum
            elif l.set_as_for_sale and l.sale_price:
                # To let as well, but with no rent quoted yet.
                l.listing_price      = l.sale_price
                l.listing_price_unit = 'sale'
            else:
                l.listing_price_unit = 'poa'

            # The custom wording is the user's to set and to clear. It was
            # falling back to whatever was there before, so an emptied box
            # quietly restored the old string.
            if 'sale_price_display' in form and sale_only:
                l.price_display = _ftext(form.get('sale_price_display'))
    # ── Commercial lease detail (INTERNAL — for records/brochure, NOT on /api/listings) ──
    setf('lease_type', 'lease_type')
    setf('rent_qualifier', 'rent_qualifier')
    setf('rent_inclusive', 'rent_inclusive')
    setf('rent_from', 'rent_from', pf)
    setf('rent_to', 'rent_to', pf)
    setf('rent_comment', 'rent_comment')
    setf('lease_length_years', 'lease_length_years', pi)
    setf('lease_length_months', 'lease_length_months', pi)
    setf('inside_1954_act', 'inside_1954_act')
    setf('repair_insuring', 'repair_insuring')
    setf('service_charge', 'service_charge', pf)
    l.service_charge_na   = bool(form.get('service_charge_na'))
    setf('rateable_value', 'rateable_value', pf)
    l.rateable_value_na   = bool(form.get('rateable_value_na'))
    if form.get('epc_band'):
        l.epc_band = form.get('epc_band')
    setf('parking_ratio', 'parking_ratio')
    setf('parking_rent', 'parking_rent', pf)
    setf('parking_spaces', 'parking_spaces', pi)


@app.route('/projects/<int:proj_id>/listing/new', methods=['GET', 'POST'])
def listing_new_for_project(proj_id):
    project = Project.query.get_or_404(proj_id)
    prop = project.property
    if request.method == 'POST':
        l = Listing(project_id=proj_id, property_id=prop.id if prop else None)
        _save_listing_from_form(request.form, l)
        db.session.add(l)
        db.session.commit()
        flash('Website listing created.', 'success')
        return redirect(url_for('project_detail', id=proj_id) + '#tab-listing')
    # GET: never create a second listing for a project — reopening the form on a
    # project that already has one just returns to it (this is how duplicate
    # website listings were being created).
    existing = Listing.query.filter_by(project_id=proj_id).first()
    if existing:
        flash('This project already has a website listing — editing it below.', 'info')
        return redirect(url_for('project_detail', id=proj_id) + '#tab-listing')
    # Create a blank listing immediately and drop the user on the inline form
    l = Listing(
        project_id=proj_id,
        property_id=prop.id if prop else None,
        website_category='commercial',
        listing_status='available',
        set_as_to_let=True,
    )
    db.session.add(l)
    db.session.commit()
    flash('Website listing created — fill in the details below.', 'success')
    return redirect(url_for('project_detail', id=proj_id) + '#tab-listing')


@app.route('/listings/<int:id>/edit', methods=['GET', 'POST'])
def listing_edit(id):
    l = Listing.query.get_or_404(id)
    project = Project.query.get(l.project_id) if l.project_id else None
    prop = l.prop
    if request.method == 'POST':
        _save_listing_from_form(request.form, l)
        db.session.commit()
        flash('Listing updated.', 'success')
        if project:
            return redirect(url_for('project_detail', id=project.id) + '#tab-listing')
        return redirect(url_for('property_detail', id=prop.id) if prop else url_for('projects_list'))
    # GET: redirect to the inline form on the project detail page
    if project:
        return redirect(url_for('project_detail', id=project.id) + '#tab-listing')
    return redirect(url_for('property_detail', id=prop.id) if prop else url_for('projects_list'))


@app.route('/listings/<int:id>/delete', methods=['POST'])
@requires('delete')
def listing_delete(id):
    l = Listing.query.get_or_404(id)
    proj_id = l.project_id
    prop_id = l.property_id
    db.session.delete(l)
    db.session.commit()
    flash('Listing removed.', 'info')
    if proj_id:
        return redirect(url_for('project_detail', id=proj_id))
    return redirect(url_for('property_detail', id=prop_id) if prop_id else url_for('projects_list'))


# Legacy route kept for backward compatibility
@app.route('/properties/<int:prop_id>/listings/new', methods=['GET', 'POST'])
def listing_new(prop_id):
    prop = Property.query.get_or_404(prop_id)
    if request.method == 'POST':
        l = Listing(property_id=prop_id)
        _save_listing_from_form(request.form, l)
        db.session.add(l)
        db.session.commit()
        flash('Listing added.', 'success')
        return redirect(url_for('property_detail', id=prop_id))
    return render_template('projects/listing_form.html', project=None, prop=prop, listing=None)


# ── Public API (consumed by website) ─────────────────────────────────────────

@app.route('/health')
def health():
    """Railway polls this after every deploy. It must answer 200 without a
    session and without touching the database: anything else fails the
    deployment even though the application itself is fine.

    It also reports when this copy of the code was built. Twice now it has
    been unclear whether a change was actually running, and the guessing cost
    more than the fix — a deploy that fails leaves the previous one serving
    perfectly, so the site looks fine either way.
    """
    built = None
    try:
        built = datetime.utcfromtimestamp(
            os.path.getmtime(os.path.abspath(__file__))).isoformat(timespec='seconds')
    except Exception:
        pass
    return jsonify(status='ok', built=built), 200


@app.route('/api/listings')
def api_listings():
    # The website is driven SOLELY by project Website Listings. A property
    # appears only when its project's listing has "Show on website" on. A
    # project/instruction with no website-listed listing is NOT shown, and
    # removing/untoggling the listing removes it from the website. No fallback
    # to the legacy Property.website_listed flag.
    result = []
    # Perf: eager-load each listing's property and photos in bulk (kills the
    # N+1), and DEFER the heavy binary columns. The API only needs photo *ids*
    # to build URLs and *sizes* to know a brochure/floor-plan exists — it must
    # never pull the 130 image blobs or the PDF blobs out of Postgres, which is
    # what made this endpoint take 4-6s.
    from sqlalchemy.orm import joinedload, selectinload, load_only, defer
    listings = (Listing.query.filter_by(website_listed=True)
                .options(
                    joinedload(Listing.prop),
                    selectinload(Listing.photos).load_only(
                        ListingPhoto.id, ListingPhoto.listing_id, ListingPhoto.sort_order),
                    defer(Listing.brochure_data),
                    defer(Listing.floor_plan_data),
                )
                .all())
    if listings:
        for l in listings:
            p = l.prop
            if p is None:
                continue
            # The address as recorded. Nothing is pasted in front of it — a
            # unit number that matters is part of the address itself.
            title = _normalise_address(p.address)
            price = l.listing_price or 0
            unit  = l.listing_price_unit or 'poa'
            # Gallery: absolute URLs to each uploaded photo, served from this
            # app. Force https so images load on the https website (GitHub
            # Pages) without mixed-content blocking. Ordered by sort_order.
            base = request.host_url.replace('http://', 'https://').rstrip('/')
            # Request a card-sized thumbnail (?w=) for the first image the site
            # uses as the cover; the gallery can still request larger widths.
            photos = [base + url_for('listing_photo_image', id=ph.id) for ph in l.photos]
            result.append({
                'id':            f'cr-lst-{l.id}',
                'featured':      bool(l.featured),
                'category':      l.website_category or 'commercial',
                'status':        'sale' if unit == 'sale' else 'let',
                # The deal decides this, not a field somebody has to remember
                # to change. A transaction that goes Under Offer takes its
                # listing with it, on the website, without anybody touching
                # the listing at all.
                'listingStatus': l.effective_status,
                'type':          p.property_type or 'Property',
                'use':           l.use_class or 'office',
                'title':         title,
                'area':          l.area or p.postcode,
                'postcode':      p.postcode,
                'address':       p.address,
                'price':         price,
                'priceUnit':     unit,
                'priceDisplay':  l.price_display or None,
                'sqft':          int(l.size or p.size or 0),
                'sizeFrom':      int(l.min_size) if l.min_size else None,
                'sizeTo':        int(l.max_size) if l.max_size else None,
                'lat':           l.lat or p.lat,
                'lng':           l.lng or p.lng,
                'added':         l.created_at.strftime('%Y-%m-%d'),
                # Deliberately null when nothing has been uploaded. This used to
                # fall back to a stock Unsplash id, so a listing with no
                # photographs showed a stranger's building on the website.
                'photo':         None,
                'photos':        photos,
                'blurb':         l.blurb or p.blurb or p.description or '',
                'beds':          l.beds or p.beds,
                'baths':         l.baths or p.baths,
                'measurement':   l.measurement_type or ('GIA' if l.website_category == 'residential' else None),
                'keyTerms':      key_terms_text(l.key_terms) or None,
                'keyTermsList':  key_terms_list(l.key_terms) or None,
                'locationText':  l.location_description or None,
                'yield':         l.initial_yield or None,
                'tenure':        l.investment_vacant or l.residential_use or None,
                'saleTenure':    l.tenure or None,
                'leaseYears':    l.lease_years_remaining or None,
                'vacantPossession': l.investment_vacant == 'Vacant Possession',
                'brochureUrl':   (base + url_for('listing_brochure_download', id=l.id)) if l.brochure_size else None,
                'floorPlanUrl':  (base + url_for('listing_floorplan_download', id=l.id)) if l.floor_plan_size else None,
                'pricePerSqft':  round((l.listing_price or 0) / int(l.size or p.size), 2)
                                 if (unit == 'pa' and int(l.size or p.size or 0) > 0) else None,
                # The service charge and the EPC as the listing holds them —
                # the same fields the CRM edits and the brochure prints, sent
                # out rather than kept a second time for the website. Written
                # out here so the site has the words to show and does not have
                # to know how a service charge is phrased.
                'serviceCharge': _listing_service_charge(l),
                'epc':           (l.epc_band or None),
            })
    resp = jsonify(result)
    # Always serve fresh data so admin changes (remove/toggle) show on the
    # website without waiting on a stale browser/CDN cache.
    resp.headers['Cache-Control'] = 'no-store, max-age=0'
    return resp


# ── Microsoft 365 ────────────────────────────────────────────────────────────

@app.route('/admin/microsoft')
@requires('admin')
def admin_microsoft():
    """What is connected to Microsoft 365, and what it is keeping in step."""
    from datetime import timedelta as _td
    mirrored = DiaryEvent.query.filter(DiaryEvent.ms_event_id.isnot(None)).count()
    from_outlook = DiaryEvent.query.filter_by(created_by='Outlook').count()
    contacts_shared = Contact.query.filter(Contact.ms_contact_id.isnot(None)).count()
    last = (DiaryEvent.query.filter(DiaryEvent.synced_at.isnot(None))
            .order_by(DiaryEvent.synced_at.desc()).first())
    return render_template(
        'admin/microsoft.html',
        status=ms_graph.connection_status(),
        mailbox=ms_graph.MAILBOX,
        mirrored=mirrored, from_outlook=from_outlook,
        contacts_shared=contacts_shared,
        contacts_total=Contact.query.count(),
        last_sync=last.synced_at if last else None,
        email_configured=_email_configured())


def _email_configured():
    try:
        from email_sync import check_configured
        return check_configured()
    except Exception:
        return False


@app.route('/admin/microsoft/calendar-pull', methods=['POST'])
@requires('admin')
def admin_ms_calendar_pull():
    """Bring appointments made in Outlook into the diary."""
    report = ms_sync.pull_events(app, db, DiaryEvent)
    if report['error']:
        flash(f"Could not read the calendar: {report['error']}", 'danger')
    else:
        flash(f"Calendar checked: {report['added']} new, "
              f"{report['updated']} updated.", 'success')
        audit('sync', entity='DiaryEvent', detail='pulled from Outlook')
    return redirect(url_for('admin_microsoft'))


@app.route('/admin/microsoft/calendar-push', methods=['POST'])
@requires('admin')
def admin_ms_calendar_push():
    """Put every CRM appointment into Outlook, for a first run."""
    sent = failed = 0
    for ev in DiaryEvent.query.filter(DiaryEvent.created_by != 'Outlook').all():
        ok, _ = ms_sync.push_event(app, db, ev)
        sent += 1 if ok else 0
        failed += 0 if ok else 1
    flash(f'{sent} appointment(s) sent to Outlook'
          + (f', {failed} could not be sent.' if failed else '.'),
          'success' if not failed else 'warning')
    audit('sync', entity='DiaryEvent', detail='pushed to Outlook')
    return redirect(url_for('admin_microsoft'))


@app.route('/admin/microsoft/contacts-push', methods=['POST'])
@requires('admin')
def admin_ms_contacts_push():
    """Mirror the address book into Outlook contacts."""
    report = ms_sync.push_all_contacts(app, db, Contact)
    if report['error']:
        flash(report['error'], 'danger')
    else:
        flash(f"{report['sent']} contact(s) shared with Outlook"
              + (f", {report['failed']} could not be." if report['failed'] else '.'),
              'success' if not report['failed'] else 'warning')
        audit('sync', entity='Contact', detail='pushed to Outlook')
    return redirect(url_for('admin_microsoft'))


# ── Enquiries: clearing out the ones that were ordinary emails ───────────────

# The only two things that are enquiries. Both arrive by email, but an email
# is not an enquiry: these are leads, and everything else in the mailbox is
# correspondence that belongs in the mailbox.
GENUINE_ENQUIRY_SOURCES = ('Website', 'Zoopla')


def _is_from_the_mailbox(enq):
    """Whether this enquiry was built out of an email.

    Said three ways, because the old sync did not always record a source. It
    filed the message with its Microsoft id against the enquiry, which nothing
    else does, and wrote the subject as "Email - ...", which nothing else
    writes either.
    """
    if (enq.source or '').strip().lower() == 'email':
        return True
    subject = (enq.subject or '').strip().lower()
    if subject.startswith('email ') or subject.startswith('email\u2014') \
            or subject.startswith('email -') or subject.startswith('email\u2013'):
        return True
    return db.session.query(
        EnquiryNote.query.filter(EnquiryNote.enquiry_id == enq.id,
                                 EnquiryNote.ms_message_id.isnot(None))
        .exists()).scalar()


def _enquiries_to_purge():
    """Every enquiry that is really just an email.

    Anything from the website or Zoopla is a lead and is kept, whatever else is
    true of it. Of the rest, the ones that came out of the mailbox go.
    """
    out = []
    for enq in Enquiry.query.order_by(Enquiry.created_at.desc()).all():
        if (enq.source or '').strip() in GENUINE_ENQUIRY_SOURCES:
            continue
        if _is_from_the_mailbox(enq):
            out.append(enq)
    return out


def _email_sourced_enquiries():
    """What the clean-up page lists: the same enquiries the purge takes."""
    return _enquiries_to_purge()


def _unmatched_enquiries():
    """The enquiries that are not against a property.

    An enquiry with no property is one nobody tied to a building: either it
    never was about one, or the match was never made. The difference does not
    show in the record, which is why this is listed before it is acted on.
    """
    return (Enquiry.query
            .filter(Enquiry.property_id.is_(None))
            .order_by(Enquiry.created_at.desc()))


@app.route('/admin/financial-check', methods=['GET'])
@requires('publish')
def admin_financial_check():
    """Every transaction against the figures it feeds, and why.

    A card reading zero is either a sum of nothing or a sum of records that
    did not qualify, and the card cannot say which. This lists each deal with
    the fields the figures are worked out from, so an empty figure can be
    traced to the record that is missing something rather than guessed at.
    """
    rows = []
    this_month = _month_start(date.today())
    for t in Transaction.query.order_by(Transaction.id).all():
        counts = t.counts_towards_totals
        rows.append({
            't': t,
            'counts': counts,
            'kind': t.kind_label,
            'basis': t.commission_basis,
            'percent': t.fee_percent_effective,
            'fixed': t.fixed_fee_effective,
            'net': t.net_commission,
            'is_billed': t.is_billed,
            'billed_this_month': bool(t.is_billed
                                      and _in_month(t.invoice_date, this_month)),
            'why': _financial_check_why(t, counts),
        })
    return render_template('admin/financial_check.html', rows=rows,
                           this_month=this_month.strftime('%B %Y'))


def _financial_check_why(t, counts):
    """What is stopping this deal reaching the figures, in plain words."""
    notes = []
    if not counts:
        notes.append(f'excluded: status is {t.status or "not set"}')
        return notes
    if not t.commission_basis:
        notes.append('no agreed value, sale price or rent, so it adds nothing '
                     'to Sales or Lettings value')
    if not t.invoice_date:
        notes.append('no invoice date, so it is not counted as billed')
    elif t.status == 'Draft':
        notes.append('still a draft, so it is not counted as billed')
    if not t.net_commission:
        if t.invoice_date:
            notes.append('counted as billed but adds nothing: no fee rate and '
                         'no value to apply one to. Put what was invoiced in '
                         'Commission invoiced on the transaction')
        else:
            notes.append('no fee percentage or fixed fee, on the deal or the '
                         'instruction, so the commission works out at nothing')
    elif t.commission_invoiced is not None:
        notes.append(f'billed at the invoiced figure of '
                     f'{money_gbp(t.commission_invoiced)}, not the fee rate')
    return notes


@app.route('/admin/enquiry-cleanup', methods=['GET'])
@requires('publish')
def admin_enquiry_cleanup():
    """What would be removed from the enquiries, shown before anything goes.

    The mailbox sync used to turn every incoming email into an enquiry. It no
    longer does. This lists what that left behind so it can be read over first
    -- nothing is deleted until the button on this page is pressed.
    """
    doomed = _email_sourced_enquiries()
    by_source = {}
    for e in Enquiry.query.all():
        key = (e.source or '(none)')
        by_source[key] = by_source.get(key, 0) + 1
    unmatched = _unmatched_enquiries().all()
    return render_template('admin/enquiry_cleanup.html',
                           doomed=doomed, by_source=sorted(by_source.items()),
                           unmatched=unmatched,
                           total=Enquiry.query.count(),
                           genuine=GENUINE_ENQUIRY_SOURCES)


@app.route('/admin/enquiry-cleanup/run', methods=['POST'])
@requires('publish')
def admin_enquiry_cleanup_run():
    """Remove the enquiries that were only ever emails, and their notes."""
    if (request.form.get('confirm') or '').strip().lower() != 'remove':
        flash('Nothing was removed. Type "remove" to confirm.', 'error')
        return redirect(url_for('admin_enquiry_cleanup'))

    doomed = _email_sourced_enquiries()
    removed = 0
    for enq in doomed:
        EnquiryNote.query.filter_by(enquiry_id=enq.id).delete(
            synchronize_session=False)
        db.session.delete(enq)
        removed += 1
    db.session.commit()
    audit('delete', entity='Enquiry', entity_id=None,
          detail=f'{removed} email-sourced enquiries removed')
    flash(f'{removed} enquiries that were ordinary emails have been removed. '
          'Website and portal enquiries were not touched.', 'success')
    return redirect(url_for('admin_enquiry_cleanup'))


@app.route('/admin/enquiry-cleanup/unmatched', methods=['POST'])
@requires('publish')
def admin_enquiry_cleanup_unmatched():
    """Remove every enquiry that is not against a property, and its notes.

    A wider sweep than the email one: an enquiry from the website or a portal
    goes too if nobody ever tied it to a building. That is why the page lists
    them first and this needs typing to confirm.
    """
    if (request.form.get('confirm') or '').strip().lower() != 'remove':
        flash('Nothing was removed. Type "remove" to confirm.', 'error')
        return redirect(url_for('admin_enquiry_cleanup'))

    doomed = _unmatched_enquiries().all()
    removed = 0
    for enq in doomed:
        EnquiryNote.query.filter_by(enquiry_id=enq.id).delete(
            synchronize_session=False)
        db.session.delete(enq)
        removed += 1
    db.session.commit()
    audit('delete', entity='Enquiry', entity_id=None,
          detail=f'{removed} enquiries with no property removed')
    flash(f'{removed} enquiries that were not against a property have been '
          'removed.', 'success')
    return redirect(url_for('admin_enquiry_cleanup'))


@app.route('/admin/zoopla', methods=['GET'])
@requires('publish')
def admin_zoopla():
    """What Zoopla is about to be told, and anything that would stop it.

    Shows the listings going out, the ones being taken down, the summaries
    Zoopla would refuse, and the BLM file itself. Login-gated by the global
    before_request guard; not in _PUBLIC_ENDPOINTS.
    """
    import zoopla_feed as zf
    cfg = zf.feed_config()

    # Everything toggled for Zoopla goes as live. Anything on the website but
    # toggled off goes too, with PUBLISHED_FLAG=0, so Zoopla takes it down
    # rather than leaving it up for ever.
    live = Listing.query.filter_by(zoopla_listed=True).order_by(Listing.id).all()
    takedown = (Listing.query.filter_by(zoopla_listed=False, website_listed=True)
                             .order_by(Listing.id).all())
    blm_text, media_files = zf.generate_feed(live + takedown, cfg['branch_id'])

    def title_of(listing):
        try:
            return listing.display_title
        except Exception:
            return f'Listing #{listing.id}'

    def summary_of(listing):
        """What Zoopla will be sent as the summary, and why it might refuse."""
        return zf.summary_problems(getattr(listing, 'strapline', None))

    blocked = [(l, summary_of(l)[0]) for l in live]
    blocked = [(l, problems) for l, problems in blocked if problems]

    return render_template('admin/zoopla.html', cfg=cfg, live=live,
                           takedown=takedown, blocked=blocked,
                           blm_text=blm_text, media_files=media_files,
                           title_of=title_of, summary_of=summary_of)


@app.route('/admin/zoopla/push', methods=['POST'])
@requires('export')
def admin_zoopla_push():
    """Generate the BLM feed and upload it (with images) to Zoopla over SFTP."""
    import zoopla_feed as zf
    cfg = zf.feed_config()
    live = Listing.query.filter_by(zoopla_listed=True).order_by(Listing.id).all()
    takedown = (Listing.query.filter_by(zoopla_listed=False, website_listed=True)
                             .order_by(Listing.id).all())
    # A listing whose summary Zoopla will not take is held back rather than
    # sent in a form nobody chose. The rest still go.
    held = [(l, zf.summary_problems(getattr(l, 'strapline', None))[0]) for l in live]
    held = [(l, p) for l, p in held if p]
    sending = [l for l in live if l not in {h[0] for h in held}]

    blm_text, media_files = zf.generate_feed(sending + takedown, cfg['branch_id'])
    ok, msg = zf.upload_feed(blm_text, media_files, cfg)
    audit('publish' if ok else 'denied', entity='Listing',
          detail=(f'Zoopla feed: {len(sending)} sent, {len(held)} held back'
                  + ('' if ok else f' — {msg[:180]}')))
    if held:
        msg += (' ' + f'{len(held)} listing(s) were not sent because their '
                'Zoopla summary is missing or too long.')
    colour = '#1b7a3f' if ok else '#b91c1c'
    heading = 'Feed pushed to Zoopla' if ok else 'Push failed'
    return f'''<!doctype html><meta charset=utf-8>
<body style="font-family:system-ui,Arial;max-width:640px;margin:60px auto;padding:0 20px;color:#111">
<h2 style="color:{colour}">{heading}</h2>
<p>{msg}</p>
<p style="color:#6b7280;font-size:13px">Sent {len(sending)} live listing(s). Zoopla ingests the feed on its own schedule, so changes appear on the portal after their next pickup — not instantly.</p>
<p><a href="{url_for('admin_zoopla')}" style="display:inline-block;margin-top:10px;background:#0e1f44;color:#fff;padding:10px 18px;border-radius:6px;text-decoration:none">← Back to Zoopla feed</a></p>
</body>'''


def _migrate_security_columns():
    """Add the role, MFA and audit columns. Idempotent."""
    from sqlalchemy import text, inspect
    with app.app_context():
        insp = inspect(db.engine)
        existing = {c['name'] for c in insp.get_columns('users')}
        cols = [('role', f"TEXT DEFAULT '{DEFAULT_ROLE}'"), ('totp_secret', 'TEXT'),
                ('mfa_enabled', 'BOOLEAN DEFAULT FALSE'), ('last_login_at', 'TIMESTAMP')]
        with db.engine.connect() as conn:
            for name, ddl in cols:
                if name not in existing:
                    conn.execute(text(f'ALTER TABLE users ADD COLUMN {name} {ddl}'))
            conn.commit()


def _migrate_email_columns():
    from sqlalchemy import text, inspect
    with app.app_context():
        insp = inspect(db.engine)
        existing = {col['name'] for col in insp.get_columns('enquiry_notes')}
        if 'ms_message_id' not in existing:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE enquiry_notes ADD COLUMN ms_message_id TEXT'))
                conn.commit()


def _ensure_default_user():
    with app.app_context():
        if not User.query.first():
            pw = os.environ.get('APP_PASSWORD', 'changeme')
            db.session.add(User(username='admin', password_hash=generate_password_hash(pw)))
            db.session.commit()
            if pw == 'changeme':
                print("WARNING: No APP_PASSWORD env var set. Default password is 'changeme' — change it.")


def _migrate_project_columns():
    from sqlalchemy import text, inspect
    with app.app_context():
        insp = inspect(db.engine)
        proj_existing = {col['name'] for col in insp.get_columns('projects')}
        proj_cols = [
            ('instruction_type', 'TEXT'), ('fee_percent', 'REAL'), ('fee_fixed', 'REAL'),
            ('available_from', 'TEXT'),   ('next_call', 'TEXT'),
            ('client_phone', 'TEXT'),     ('client_mobile', 'TEXT'),
            ('client_email', 'TEXT'),     ('key_contact', 'TEXT'),
            ('landlord_name', 'TEXT'),    ('agent_assigned', 'TEXT'),
            ('location_description', 'TEXT'),
        ]
        cont_existing  = {col['name'] for col in insp.get_columns('contacts')}
        prop_existing  = {col['name'] for col in insp.get_columns('properties')}
        trans_existing = {col['name'] for col in insp.get_columns('transactions')}

        prop_extra = [
            ('residential_use',       'TEXT'),
            ('listing_size',          'REAL'),
            ('listing_size_unit',     'TEXT'),
            ('brochure_data',         'BLOB'),
            ('brochure_filename',     'TEXT'),
            ('brochure_size',         'INTEGER'),
            ('floor_plan_data',       'BLOB'),
            ('floor_plan_filename',   'TEXT'),
            ('floor_plan_size',       'INTEGER'),
        ]
        trans_cols = [
            ('description',       'TEXT'), ('niy',              'REAL'),
            ('giy',               'REAL'), ('capital_rate_psf', 'REAL'),
            ('wault',             'REAL'), ('passing_income',   'REAL'),
            ('income_pct',        'REAL'), ('erv',              'REAL'),
            ('tenant_covenant',   'TEXT'), ('written_analysis', 'TEXT'),
            ('done_by',           'TEXT'), ('third_party_name', 'TEXT'),
            ('part_or_floor',     'TEXT'), ('source',           'TEXT'),
            ('source_contact',    'TEXT'), ('nda',              'BOOLEAN DEFAULT FALSE'),
            ('size_units',        'TEXT'), ('size_basis',       'TEXT'),
            ('demise_description','TEXT'), ('incentive_years',  'REAL'),
            ('headline_rate',     'REAL'), ('headline_rate_unit','TEXT'),
            ('net_rate',          'REAL'), ('next_break_date',  'TEXT'),
            ('no_break',          'BOOLEAN DEFAULT FALSE'),
            ('next_review_date',  'TEXT'), ('no_review',        'BOOLEAN DEFAULT FALSE'),
            ('review_type',       'TEXT'), ('repair',           'TEXT'),
            ('alienation',        'TEXT'), ('primary_use_class','TEXT'),
            ('lt_act',            'TEXT'), ('epc_rating',       'TEXT'),
            ('fitted',            'TEXT'),
            # Fee, invoicing and the parties behind them.
            ('reference',         'TEXT'), ('status',           'TEXT'),
            ('fee_earner',        'TEXT'), ('client',           'TEXT'),
            ('project_id',        'INTEGER'),
            ('agreed_value',      'REAL'), ('fee_type',         'TEXT'),
            ('fee_percent',       'REAL'), ('fixed_fee',        'REAL'),
            ('vat_rate',          'REAL'), ('invoice_number',   'TEXT'),
            ('invoice_date',      'DATE'), ('payment_due_date', 'DATE'),
            ('completion_date',   'DATE'), ('terms_agreed_date','DATE'),
            ('agreement_type',    'TEXT'),
            ('commission_invoiced', 'REAL'),
            ('client_solicitor_contact_id', 'INTEGER'),
            ('other_solicitor_contact_id',  'INTEGER'),
            ('expected_completion_date', 'DATE'),
            ('solicitors_instructed_date', 'DATE'),
            ('client_solicitor',       'TEXT'),
            ('client_solicitor_firm',  'TEXT'),
            ('client_solicitor_email', 'TEXT'),
            ('client_solicitor_phone', 'TEXT'),
            ('other_solicitor',        'TEXT'),
            ('other_solicitor_firm',   'TEXT'),
            ('other_solicitor_email',  'TEXT'),
            ('other_solicitor_phone',  'TEXT'),
        ]

        with db.engine.connect() as conn:
            for col_name, col_def in proj_cols:
                if col_name not in proj_existing:
                    conn.execute(text(f'ALTER TABLE projects ADD COLUMN {col_name} {col_def}'))
            for col_name, col_def in prop_extra:
                if col_name not in prop_existing:
                    conn.execute(text(f'ALTER TABLE properties ADD COLUMN {col_name} {col_def}'))
            for col_name, col_def in trans_cols:
                if col_name not in trans_existing:
                    conn.execute(text(f'ALTER TABLE transactions ADD COLUMN {col_name} {col_def}'))
            conn.commit()

        # Give every transaction a reference. These are identifiers, not
        # figures: nothing about the money is guessed or filled in here.
        try:
            missing = Transaction.query.filter(
                db.or_(Transaction.reference.is_(None), Transaction.reference == '')
            ).order_by(Transaction.id).all()
            if missing:
                used = {r for (r,) in db.session.query(Transaction.reference)
                        .filter(Transaction.reference.isnot(None)).all()}
                nxt = 1
                for t in missing:
                    while f'TR-{nxt:04d}' in used:
                        nxt += 1
                    t.reference = f'TR-{nxt:04d}'
                    used.add(t.reference)
                db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not give transactions their references')

        # Organisations gain their commercial-agency fields. Every one is new
        # and nullable: nothing already recorded is read, moved or overwritten,
        # and the free-text landlord/client/tenant names on projects and
        # transactions are deliberately left exactly as they are.
        org_cols = [
            ('trading_name',    'TEXT'), ('legal_name',      'TEXT'),
            ('fee_earner',      'TEXT'), ('source',          'TEXT'),
            ('main_contact_id', 'INTEGER'),
            ('company_number',  'TEXT'), ('vat_number',      'TEXT'),
            ('registered_address', 'TEXT'), ('trading_address', 'TEXT'),
            ('companies_house_status', 'TEXT'),
            ('incorporated_on', 'DATE'), ('nature_of_business', 'TEXT'),
            ('aml_status',      'TEXT'), ('aml_reviewed_on', 'DATE'),
            ('beneficial_owners', 'TEXT'), ('verification_notes', 'TEXT'),
            ('marketing_consent', 'BOOLEAN DEFAULT FALSE'),
            ('accounts_contact', 'TEXT'), ('accounts_email',  'TEXT'),
            ('invoice_address', 'TEXT'), ('payment_terms',    'TEXT'),
            ('vat_status',      'TEXT'), ('accounts_notes',   'TEXT'),
        ]
        _add_columns('organisations', org_cols)

        # An organisation that already carried a single type keeps it, now as
        # one of the several it is allowed to hold. Nothing is invented: only
        # the type already on the record is carried across, and only once.
        try:
            for org in Organisation.query.filter(Organisation.org_type.isnot(None)).all():
                if org.org_type and org.org_type not in {t.name for t in org.types}:
                    db.session.add(OrganisationType(organisation_id=org.id,
                                                    name=org.org_type))
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not carry organisation types across')

        # ── Staff assignment ────────────────────────────────────────────
        # Records now point at a user rather than holding a typed name. The
        # typed name stays in its own column: it is the evidence for the link,
        # and the only record of anything that could not be identified.
        _add_columns('users', [('full_name', 'TEXT'), ('email', 'TEXT'),
                               ('active', 'BOOLEAN DEFAULT TRUE'),
                               ('can_earn_fees', 'BOOLEAN DEFAULT TRUE')])
        for table in ('transactions', 'organisations', 'enquiries', 'projects',
                      'project_services', 'contacts'):
            _add_columns(table, [('fee_earner_id', 'INTEGER')])
        for table in ('projects', 'properties'):
            _add_columns(table, [('client_contact_id', 'INTEGER')])
        _add_columns('listings', [('strapline', 'TEXT')])

        try:
            _restyle_transaction_statuses()
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not bring transaction statuses to one casing')

        try:
            _name_the_users()
            _link_fee_earners()
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not map the fee earners')

        cont_cols = [
            ('req_category', 'TEXT'),      ('req_property_type', 'TEXT'),
            ('req_use_class', 'TEXT'),     ('req_area', 'TEXT'),
            ('req_size_min', 'REAL'),      ('req_size_max', 'REAL'),
            ('req_budget_min', 'REAL'),    ('req_budget_max', 'REAL'),
            ('req_budget_unit', 'TEXT'),   ('req_notes', 'TEXT'),
            ('address', 'TEXT'),           ('postcode', 'TEXT'),
        ]
        _add_columns('contacts', cont_cols)


def _migrate_listing_columns():
    """Add new listing columns to existing properties table if missing."""
    from sqlalchemy import text, inspect
    with app.app_context():
        insp = inspect(db.engine)
        existing = {col['name'] for col in insp.get_columns('properties')}
        new_cols = [
            ('website_listed',     'BOOLEAN DEFAULT FALSE'),
            ('website_category',   'TEXT'),
            ('listing_status',     'TEXT'),
            ('featured',           'BOOLEAN DEFAULT FALSE'),
            ('area',               'TEXT'),
            ('use_class',          'TEXT'),
            ('listing_price',      'REAL'),
            ('listing_price_unit', 'TEXT'),
            ('price_display',      'TEXT'),
            ('beds',               'INTEGER'),
            ('baths',              'INTEGER'),
            ('lat',                'REAL'),
            ('lng',                'REAL'),
            ('photo_id',           'TEXT'),
            ('blurb',              'TEXT'),
        ]
        with db.engine.connect() as conn:
            for col_name, col_def in new_cols:
                if col_name not in existing:
                    conn.execute(text(f'ALTER TABLE properties ADD COLUMN {col_name} {col_def}'))
            conn.commit()


def _migrate_enquiry_columns():
    from sqlalchemy import text, inspect
    with app.app_context():
        insp = inspect(db.engine)
        existing = {col['name'] for col in insp.get_columns('enquiries')}
        new_cols = [
            ('req_size_min','REAL'),('req_size_max','REAL'),
            ('req_budget_min','REAL'),('req_budget_max','REAL'),
            ('req_budget_unit','TEXT'),('req_use_class','TEXT'),('req_category','TEXT'),
            ('last_contact_date','TEXT'),('next_follow_up','TEXT'),
            ('source','TEXT'),
            ('stage',"TEXT DEFAULT 'Enquiry Received'"),('stage_changed_on','DATE'),
            ('req_area','TEXT'),('req_property_type','TEXT'),('req_tenure','TEXT'),
            ('req_occupation_date','DATE'),('req_notes','TEXT'),
            ('preferred_contact','TEXT'),('priority','TEXT'),
            ('next_action','TEXT'),('next_call_date','DATE'),
            ('archived','BOOLEAN DEFAULT FALSE'),
            ('caller_name','TEXT'),('caller_company','TEXT'),
            ('caller_phone','TEXT'),('caller_email','TEXT'),
        ]
        with db.engine.connect() as conn:
            for col_name, col_def in new_cols:
                if col_name not in existing:
                    conn.execute(text(f'ALTER TABLE enquiries ADD COLUMN {col_name} {col_def}'))
            conn.commit()


def _migrate_document_columns():
    from sqlalchemy import text, inspect
    with app.app_context():
        insp = inspect(db.engine)
        existing = {col['name'] for col in insp.get_columns('project_documents')}
        new_cols = [('file_data', 'BYTEA'), ('file_mime', 'TEXT'), ('file_size', 'INTEGER')]
        with db.engine.connect() as conn:
            for col_name, col_def in new_cols:
                if col_name not in existing:
                    conn.execute(text(f'ALTER TABLE project_documents ADD COLUMN {col_name} {col_def}'))
            conn.commit()


def _migrate_listings_table_columns():
    """Add any missing columns to the listings table."""
    from sqlalchemy import text, inspect
    insp = inspect(db.engine)
    if 'listings' not in insp.get_table_names():
        return
    existing = {col['name'] for col in insp.get_columns('listings')}
    new_cols = [
        ('project_id',           'INTEGER'),
        ('unit_name',            'TEXT'),
        ('zoopla_listed',        'BOOLEAN DEFAULT FALSE'),
        ('residential_use',      'TEXT'),
        ('min_size',             'REAL'),
        ('max_size',             'REAL'),
        ('measurement_std',      'TEXT'),
        ('total_size',           'REAL'),
        ('self_contained',       'BOOLEAN DEFAULT FALSE'),
        ('add_on_factor',        'REAL'),
        ('build_status',         'TEXT'),
        ('set_as_to_let',        'BOOLEAN DEFAULT TRUE'),
        ('lease_type',           'TEXT'),
        ('rent_qualifier',       'TEXT'),
        ('rent_inclusive',       'TEXT'),
        ('rent_from',            'REAL'),
        ('rent_to',              'REAL'),
        ('rent_comment',         'TEXT'),
        ('rent_on_application',  'BOOLEAN DEFAULT FALSE'),
        ('possession_now',       'BOOLEAN DEFAULT FALSE'),
        ('possession_quarter',   'TEXT'),
        ('possession_year',      'INTEGER'),
        ('possession_comment',   'TEXT'),
        ('lease_length_months',  'INTEGER'),
        ('lease_length_years',   'INTEGER'),
        ('lease_length_comment', 'TEXT'),
        ('inside_1954_act',      'TEXT'),
        ('repair_insuring',      'TEXT'),
        ('set_as_for_sale',      'BOOLEAN DEFAULT FALSE'),
        ('sale_price',           'REAL'),
        ('sale_price_display',   'TEXT'),
        ('service_charge',       'REAL'),
        ('service_charge_na',    'BOOLEAN DEFAULT FALSE'),
        ('service_charge_comment','TEXT'),
        ('rateable_value',       'REAL'),
        ('rateable_value_na',    'BOOLEAN DEFAULT FALSE'),
        ('rates_multiplier',     'REAL'),
        ('rates_payable',        'REAL'),
        ('epc_band',             'TEXT'),
        ('epc_band_potential',   'TEXT'),
        ('vat_comment',          'TEXT'),
        ('legal_fees',           'TEXT'),
        ('parking_ratio',        'TEXT'),
        ('parking_rent',         'REAL'),
        ('parking_rent_na',      'BOOLEAN DEFAULT FALSE'),
        ('parking_spaces',       'INTEGER'),
        ('summary_text',         'TEXT'),
        ('key_points',           'TEXT'),
        ('amenities',            'TEXT'),
        ('availability_reason',  'TEXT'),
        ('key_terms',            'TEXT'),
        ('location_description', 'TEXT'),
        ('initial_yield',        'REAL'),
        ('investment_vacant',    'TEXT'),
        ('tenure',               'TEXT'),
        ('lease_years_remaining','INTEGER'),
        ('lat',                  'REAL'),
        ('lng',                  'REAL'),
        ('brochure_data',        'BYTEA'),
        ('brochure_filename',    'TEXT'),
        ('brochure_size',        'INTEGER'),
        ('floor_plan_data',      'BYTEA'),
        ('floor_plan_filename',  'TEXT'),
        ('floor_plan_size',      'INTEGER'),
        ('updated_at',           'TIMESTAMP'),
        ('website_published_at', 'TIMESTAMP'),
        ('zoopla_published_at',  'TIMESTAMP'),
        ('epc_data',             'BYTEA'),
        ('epc_filename',         'TEXT'),
        ('epc_size',             'INTEGER'),
    ]
    with db.engine.connect() as conn:
        for col_name, col_def in new_cols:
            if col_name not in existing:
                conn.execute(text(f'ALTER TABLE listings ADD COLUMN {col_name} {col_def}'))
        # Widen text columns that db.create_all() first made too small (e.g. VARCHAR(5)
        # for epc_band, VARCHAR(30) for repair_insuring). Postgres enforces VARCHAR
        # length and 500s on longer dropdown values like "Not Required" or
        # "FRI — Full Repairing & Insuring"; SQLite ignores length so it only bit live.
        # Converting to TEXT removes the limit. Postgres-only (SQLite can't ALTER TYPE).
        if db.engine.dialect.name == 'postgresql':
            for col in ('epc_band', 'epc_band_potential', 'repair_insuring',
                        'inside_1954_act', 'rent_qualifier', 'rent_inclusive', 'lease_type'):
                conn.execute(text(f'ALTER TABLE listings ALTER COLUMN {col} TYPE TEXT'))
        conn.commit()


def _seed_listings_from_properties():
    """One-time: create Listing records from properties that have website_listed=True."""
    with app.app_context():
        if Listing.query.count() > 0:
            return
        props = Property.query.filter_by(website_listed=True).all()
        for p in props:
            db.session.add(Listing(
                property_id=p.id, unit_name=None,
                website_listed=True, listing_status=p.listing_status or 'available',
                featured=bool(p.featured), website_category=p.website_category,
                use_class=p.use_class, area=p.area,
                listing_price=p.listing_price, listing_price_unit=p.listing_price_unit,
                price_display=p.price_display,
                size=p.size, measurement_type=p.measurement_type,
                beds=p.beds, baths=p.baths,
                lat=p.lat, lng=p.lng,
                photo_id=p.photo_id, blurb=p.blurb,
            ))
        db.session.commit()


def _seed_project_listings():
    """Ensure every website-listed Property has a Project + project-managed Listing.

    Idempotent: skips any property that already has a Listing, so it is safe to
    call on every startup. On a fresh database this gives each website property a
    Project and a project-linked Listing, so the public website is driven by
    project-managed listings and each listing is editable from its project.
    Assumes an active app context (provided by serve.py / __main__).
    """
    for p in Property.query.filter_by(website_listed=True).all():
        if Listing.query.filter_by(property_id=p.id).first():
            continue
        project = Project.query.filter_by(property_id=p.id).first()
        if project is None:
            project = Project(property_id=p.id,
                              name=p.address or f"Property {p.id}",
                              status='Active',
                              project_ref=allocate_project_ref(None))
            db.session.add(project)
            db.session.flush()  # assign project.id before referencing it
        db.session.add(Listing(
            project_id=project.id, property_id=p.id, unit_name=None,
            website_listed=True, listing_status=p.listing_status or 'available',
            featured=bool(p.featured), website_category=p.website_category,
            use_class=p.use_class, residential_use=p.residential_use,
            area=p.area, listing_price=p.listing_price,
            listing_price_unit=p.listing_price_unit, price_display=p.price_display,
            size=p.size or p.listing_size, measurement_type=p.measurement_type,
            beds=p.beds, baths=p.baths, photo_id=p.photo_id,
            blurb=p.blurb or p.description, lat=p.lat, lng=p.lng,
            created_at=p.created_at,
        ))
    db.session.commit()


def _sync_model_columns():
    """Add any column the models have that the database has not.

    This exists because of a fault that took production down twice.

    A migration adds its columns and then queries the model. But a SELECT built
    from a SQLAlchemy model names EVERY column the model has, not just the ones
    that migration cared about. So a migration that runs early and queries
    Contact will ask Postgres for columns that a later migration has not added
    yet, and the query fails before it can reach them. On a fresh SQLite
    database create_all() makes every column up front, so nothing shows locally;
    on a Postgres database that already has the table, create_all() adds
    nothing and boot dies.

    Ordering the migrations more carefully would fix it until the next column
    is added and somebody puts it in the wrong one. So instead this brings
    every table up to its model before any migration runs, and the individual
    migrations become a no-op for their columns.

    Deliberately conservative:

      - It only ever ADDS. It never drops a column, never changes a type, and
        never touches a row. A column in the database that the model no longer
        has is left exactly where it is.
      - Every column is added NULLABLE regardless of what the model says,
        because adding a NOT NULL column to a table that already has rows
        fails, and there is no safe value to invent for the rows already there.
      - Each column is added on its own statement. Postgres aborts a whole
        transaction on one bad statement, so a batch would lose every later
        column to one failure — and this runs at boot, so it would take the
        CRM down to fix a schema drift.
    """
    from sqlalchemy import inspect as _inspect, text as _text
    added = []
    with app.app_context():
        dialect = db.engine.dialect
        inspector = _inspect(db.engine)
        try:
            tables = set(inspector.get_table_names())
        except Exception:
            app.logger.exception('Could not read the database schema')
            return added

        for mapper in db.Model.registry.mappers:
            table = mapper.local_table
            if table is None or table.name not in tables:
                continue                      # create_all() will make it
            try:
                existing = {c['name'] for c in inspector.get_columns(table.name)}
            except Exception:
                app.logger.exception('Could not read the columns of %s', table.name)
                continue

            for column in table.columns:
                if column.name in existing:
                    continue
                try:
                    kind = column.type.compile(dialect)
                except Exception:
                    app.logger.exception('No database type for %s.%s',
                                         table.name, column.name)
                    continue
                clause = f'ALTER TABLE {table.name} ADD COLUMN {column.name} {kind}'
                default = getattr(column, 'server_default', None)
                if default is not None and getattr(default, 'arg', None) is not None:
                    clause += f' DEFAULT {default.arg}'
                try:
                    with db.engine.begin() as conn:
                        conn.execute(_text(clause))
                    added.append(f'{table.name}.{column.name}')
                except Exception:
                    app.logger.exception('Could not add %s.%s',
                                         table.name, column.name)

    if added:
        app.logger.info('Schema brought up to the models: %s', ', '.join(added))
    return added


def _add_columns(table, columns):
    """Add missing columns to a table that already exists.

    Each one runs on its own. Postgres aborts an entire transaction when a
    single statement fails, so a batch would lose every later column to one
    bad definition — and, because this runs at boot, would take the whole CRM
    down with it. A column that cannot be added is logged loudly and the rest
    still go in.
    """
    from sqlalchemy import inspect as _inspect, text as _text
    try:
        existing = {c['name'] for c in _inspect(db.engine).get_columns(table)}
    except Exception:
        app.logger.exception('Could not read the columns of %s', table)
        return []
    added, failed = [], []
    for name, ddl in columns:
        if name in existing:
            continue
        try:
            with db.engine.begin() as conn:
                conn.execute(_text(f'ALTER TABLE {table} ADD COLUMN {name} {ddl}'))
            added.append(name)
        except Exception as e:
            failed.append(name)
            app.logger.error('Could not add %s.%s (%s): %s', table, name, ddl, e)
    if added:
        app.logger.info('Added to %s: %s', table, ', '.join(added))
    if failed:
        app.logger.error('MIGRATION INCOMPLETE on %s: %s', table, ', '.join(failed))
    return failed


def _restyle_transaction_statuses():
    """Bring stored statuses to the one casing the CRM now uses.

    Only these exact strings are rewritten, so a status nobody recognises is
    left exactly as it is rather than being guessed at. Nothing about a
    transaction's money or dates is touched.
    """
    renames = {
        'In progress': 'In Progress',
        'Terms agreed': 'Terms Agreed',
        'Solicitors instructed': 'Solicitors Instructed',
        'Commission billed': 'Commission Billed',
        'Part paid': 'Part Paid',
        'Fallen through': 'Fallen Through',
    }
    changed = 0
    for old, new in renames.items():
        rows = Transaction.query.filter(Transaction.status == old).all()
        for row in rows:
            row.status = new
            changed += 1
    if changed:
        db.session.commit()
        app.logger.info('Transaction statuses: %s brought to one casing.', changed)
    odd = {t.status for t in Transaction.query.all()
           if t.status and t.status not in TRANSACTION_STATUSES}
    if odd:
        app.logger.warning(
            'Transaction statuses the CRM does not recognise, left as they are — %s',
            ', '.join(sorted(odd)))
    return changed


def _name_the_users():
    """Give the office account the name a client would recognise.

    Only filled in where it is blank, so a name entered by hand is never
    replaced. With a single account, that account is Benjamin Cowan.
    """
    people = User.query.order_by(User.id).all()
    unnamed = [u for u in people if not (u.full_name or '').strip()]
    if len(people) == 1 and unnamed:
        unnamed[0].full_name = 'Benjamin Cowan'
    for user in people:
        if user.active is None:
            user.active = True
        if user.can_earn_fees is None:
            user.can_earn_fees = True
    db.session.commit()


def _fee_earner_aliases(user):
    """The written forms of a name that certainly mean this person.

    "Benjamin Cowan", "B Cowan", "B. Cowan", "BC" and the username. Anything
    else is somebody the CRM cannot identify, and is left alone.
    """
    forms = {user.username}
    full = (user.full_name or '').strip()
    if full:
        forms.add(full)
        parts = full.split()
        if len(parts) >= 2:
            first, last = parts[0], parts[-1]
            forms.update({f'{first[0]} {last}', f'{first[0]}. {last}',
                          f'{first[0]}{last}', f'{last}, {first}',
                          ''.join(p[0] for p in parts)})
    return {re.sub(r'[^a-z0-9]', '', f.lower()) for f in forms if f}


def _link_fee_earners():
    """Point existing records at a user where the name certainly matches.

    A name matching exactly one person is linked. A name matching nobody, or
    more than one person, is left as it is and reported in the log — guessing
    would put somebody else's name on a client's instruction.
    """
    people = User.query.all()
    lookup = {}
    for user in people:
        for alias in _fee_earner_aliases(user):
            lookup.setdefault(alias, set()).add(user.id)

    pairs = [(Transaction, 'fee_earner'), (Organisation, 'fee_earner'),
             (Enquiry, 'fee_earner'), (Project, 'fee_earner'),
             (ProjectService, 'fee_earner'), (Contact, 'assigned_agent')]
    linked, unknown, ambiguous = 0, set(), set()
    for model, field in pairs:
        for row in model.query.filter(getattr(model, field).isnot(None)).all():
            if row.fee_earner_id:
                continue
            typed = getattr(row, field) or ''
            key = re.sub(r'[^a-z0-9]', '', typed.lower())
            if not key:
                continue
            found = lookup.get(key, set())
            if len(found) == 1:
                row.fee_earner_id = next(iter(found))
                linked += 1
            elif len(found) > 1:
                ambiguous.add(typed)
            else:
                unknown.add(typed)
    db.session.commit()
    if linked:
        app.logger.info('Fee earners: linked %s record(s) to a user.', linked)
    if unknown:
        app.logger.warning(
            'Fee earners: %s name(s) match no user account and were left as '
            'typed — %s', len(unknown), ', '.join(sorted(unknown)[:20]))
    if ambiguous:
        app.logger.warning(
            'Fee earners: %s name(s) match more than one user and were left as '
            'typed — %s', len(ambiguous), ', '.join(sorted(ambiguous)[:20]))
    return {'linked': linked, 'unknown': sorted(unknown),
            'ambiguous': sorted(ambiguous)}


def _migrate_contact_roles():
    """The contact_roles table. db.create_all() makes it; this is here so the
    boot sequence names it, and so a contact filed under a type that is really
    a role gets that role recorded once."""
    with app.app_context():
        db.create_all()
        # Tags live alongside roles: TEXT, which Postgres and SQLite read the
        # same way, on a table that already exists.
        _add_columns('contacts', [('tags', 'TEXT')])
        # A contact already filed as a Tenant or a Landlord is given the
        # matching role, once, so nothing has to be re-entered. Their
        # contact_type is left exactly as it is.
        # The role the CRM calls Seller was on this list as Vendor. Roles
        # already recorded under the old name are renamed, so a contact keeps
        # the role they were given and the name matches the rest of the CRM.
        renamed = ContactRole.query.filter(ContactRole.role == 'Vendor').all()
        for role in renamed:
            role.role = 'Seller'
        if renamed:
            db.session.commit()
            app.logger.info('Renamed %s Vendor role(s) to Seller', len(renamed))

        seeded = 0
        for label in ('Tenant', 'Landlord', 'Buyer', 'Seller', 'Prospective Tenant'):
            for c in Contact.query.filter(Contact.contact_type == label).all():
                if any(r.role == label for r in (c.roles or [])):
                    continue
                db.session.add(ContactRole(contact_id=c.id, role=label,
                                           notes='From the contact type on record'))
                seeded += 1
        if seeded:
            db.session.commit()
            app.logger.info('Recorded %s role(s) from existing contact types', seeded)


def _migrate_fold_unit_names():
    """Retire the unit name, without losing a genuine unit number.

    A listing carried a unit name that was pasted in front of the property
    address to make the website title. The guard only skipped it when the
    address STARTED with it, so "10 New Kings Road, Unit 3" with a unit name of
    "Unit 3" came out as "Unit 3, 10 New Kings Road, Unit 3". That is the
    repetition on the site.

    The field is going. But some unit names are the only record of which unit a
    listing is — an address of "10 New Kings Road" with a unit name of "Unit 3"
    says something the address does not. Dropping those would take a real unit
    number off the website to fix a cosmetic repeat.

    So each listing is judged on its own:

      - The unit name already appears in the address: pure repetition. Nothing
        to keep, and the title stops repeating the moment it is no longer
        pasted on.
      - It does not, and the property has only this one listing: the unit name
        is folded into the property's address, so the address itself carries
        it and the title is right from the address alone.
      - It does not, and the property has several listings: left alone and
        logged. Folding one unit's name onto an address several listings share
        would put "Unit 3" on all of them, which is worse than the repeat.

    The column is not dropped and nothing is deleted. Whatever was typed stays
    on the record.
    """
    with app.app_context():
        folded = already = ambiguous = 0
        per_property = {}
        for l in Listing.query.filter(Listing.unit_name.isnot(None)).all():
            if l.property_id:
                per_property.setdefault(l.property_id, []).append(l)

        for property_id, listings in per_property.items():
            prop = Property.query.get(property_id)
            if prop is None:
                continue
            for l in listings:
                unit = ' '.join((l.unit_name or '').split()).strip()
                if not unit:
                    continue
                address = ' '.join((prop.address or '').split()).strip()
                if unit.lower() in address.lower():
                    already += 1                      # the address says it already
                elif len(listings) == 1:
                    prop.address = f'{unit}, {address}' if address else unit
                    folded += 1
                else:
                    ambiguous += 1
                    app.logger.warning(
                        'Listing %s keeps unit name %r: property %s has %s '
                        'listings, so it cannot be folded into the address',
                        l.id, unit, property_id, len(listings))

        if folded:
            db.session.commit()
        if folded or already or ambiguous:
            app.logger.info(
                'Unit names: %s folded into the address, %s already there, '
                '%s left for review', folded, already, ambiguous)


def _migrate_transaction_references():
    """Make the transaction references unique, and stop them being reissued.

    The next reference used to be the highest in the table plus one, so a
    deleted transaction's number came round again and two created at the same
    moment could both take it. Any duplicate that left behind is given a fresh
    number here -- the oldest record keeps the one it had -- and a unique index
    then makes another impossible.
    """
    from sqlalchemy import text, inspect
    with app.app_context():
        try:
            insp = inspect(db.engine)
            if 'ref_counters' not in insp.get_table_names():
                db.create_all()

            # Anything sharing a reference: the earliest keeps it.
            seen, clashes = set(), []
            for t in Transaction.query.order_by(Transaction.id).all():
                ref = (t.reference or '').strip()
                if not ref:
                    continue
                if ref in seen:
                    clashes.append(t)
                else:
                    seen.add(ref)

            blanks = Transaction.query.filter(
                db.or_(Transaction.reference.is_(None),
                       Transaction.reference == '')).order_by(
                Transaction.id).all()

            if clashes or blanks:
                for t in clashes + blanks:
                    t.reference = None
                db.session.flush()
                for t in clashes + blanks:
                    t.reference = next_transaction_reference()
                db.session.commit()
                app.logger.info(
                    'Transaction references repaired: %s duplicate(s), %s blank',
                    len(clashes), len(blanks))

            existing = {ix['name'] for ix in insp.get_indexes('transactions')}
            if 'ix_transactions_reference_unique' not in existing:
                with db.engine.begin() as conn:
                    conn.execute(text(
                        'CREATE UNIQUE INDEX IF NOT EXISTS '
                        'ix_transactions_reference_unique '
                        'ON transactions (reference)'))
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not repair the transaction references')


def _migrate_invoice_number_floor():
    """Make sure the invoice series starts no lower than it is meant to.

    The counter is created the first time an invoice page is opened, so it can
    already exist at an earlier starting number than the firm wants. This
    raises it, and only raises it: a number that has already gone out on an
    invoice is never handed to another one.
    """
    with app.app_context():
        try:
            floor = INVOICE_NUMBER_START - 1
            row = db.session.query(RefCounter).filter_by(
                name=INVOICE_NUMBER_SERIES).one_or_none()
            if row is None:
                db.session.add(RefCounter(name=INVOICE_NUMBER_SERIES,
                                          value=floor))
                db.session.commit()
            elif (row.value or 0) < floor:
                was = row.value
                row.value = floor
                db.session.commit()
                app.logger.info('Invoice numbering raised from %s to %s',
                                was, floor)
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not set the invoice number floor')


# The firm has one fee earner, so there is nothing to choose between.
SOLE_FEE_EARNER = 'Benjamin Cowan'


def _name_key(value):
    """A name reduced to its letters, so B.cowan and Benjamin Cowan compare."""
    return ''.join(ch for ch in str(value or '').lower() if ch.isalpha())


# How the fee earner's name has been written on records over the years.
SOLE_EARNER_KEYS = {'benjamincowan', 'bencowan', 'bcowan', 'bc'}


def _looks_like_sole_earner(user):
    """Whether this account is the firm's fee earner, however it was written."""
    if _name_key(user.full_name) in SOLE_EARNER_KEYS:
        return True
    username = (user.username or '').strip().lower()
    if username.startswith('bc@'):
        return True
    return _name_key(username.split('@')[0]) in SOLE_EARNER_KEYS


def _migrate_sole_fee_earner():
    """Leave one fee earner, named properly, on every deal.

    Three things, all of which showed on the transaction list as a fee earner
    box that was wrong.

    Every account could earn fees by default, so the record offered a dropdown
    where there is nothing to choose between. The others are marked as not
    earning, and the field becomes a name. Nobody is deactivated and no
    permission is touched.

    The account itself was named in short -- B.cowan -- and so was the text
    typed on the deals that had one. Both are written out in full, once, so
    the same person is not three different names across the CRM.

    And a deal with no fee earner at all showed a dash. There is one fee
    earner, so the work is his; they are filled in.

    If no account can be matched, nothing is changed -- better a dropdown than
    the wrong person holding the work.
    """
    with app.app_context():
        try:
            everyone = User.query.filter(User.active.is_(True)).all()
            keep = [u for u in everyone if _looks_like_sole_earner(u)]
            if len(keep) != 1:
                app.logger.info(
                    'Fee earner left as a choice: %s active account(s) and %s '
                    'match "%s"', len(everyone), len(keep), SOLE_FEE_EARNER)
                return
            sole = keep[0]

            # Named in full, wherever the name is kept.
            if (sole.full_name or '').strip() != SOLE_FEE_EARNER:
                sole.full_name = SOLE_FEE_EARNER

            stood_down = 0
            for user in everyone:
                if user.id != sole.id and user.can_earn_fees:
                    user.can_earn_fees = False
                    stood_down += 1

            named = assigned = 0
            for t in Transaction.query.all():
                if not t.fee_earner_id:
                    t.fee_earner_id = sole.id
                    assigned += 1
                # The short form is the same person written badly, so it goes.
                if t.fee_earner and _name_key(t.fee_earner) in SOLE_EARNER_KEYS \
                        and t.fee_earner != SOLE_FEE_EARNER:
                    t.fee_earner = SOLE_FEE_EARNER
                    named += 1

            for p in Project.query.all():
                if not p.fee_earner_id:
                    p.fee_earner_id = sole.id
                if p.fee_earner and _name_key(p.fee_earner) in SOLE_EARNER_KEYS \
                        and p.fee_earner != SOLE_FEE_EARNER:
                    p.fee_earner = SOLE_FEE_EARNER

            db.session.commit()
            app.logger.info(
                'Fee earning left with %s; %s account(s) stood down, %s deal(s) '
                'given a fee earner, %s renamed from the short form',
                sole.display_name, stood_down, assigned, named)
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not settle the sole fee earner')


def _infer_transaction_kind(t):
    """What a transaction's own contents say it is, where they say it plainly.

    Only used to put right records the dropdown retyped before it was fixed,
    and only where the answer is not in doubt: a deal naming a landlord or a
    tenant, or carrying a rent or lease dates, and naming neither a vendor nor
    a purchaser, is a letting. The other way round is a sale. Anything mixed
    or silent returns None and is left exactly as it is.
    """
    def has(*values):
        return any(str(v).strip() for v in values if v not in (None, ''))

    letting = has(t.landlord, t.tenant) or bool(t.rent_pa) \
        or bool(t.lease_start) or bool(t.lease_end) \
        or (t.tenure_type or '').strip().lower() == 'leasehold'
    sale = has(t.vendor, t.purchaser)

    if letting and not sale:
        return 'Letting'
    if sale and not letting:
        return 'Sale'
    return None


def _migrate_transaction_kind_from_evidence():
    """Put right the records the old dropdown retyped, where the deal says so.

    _migrate_transaction_kind_mismatches() can only help a transaction whose
    instruction settles the kind. One hanging off an appraisal, a prospect or
    no instruction at all kept whatever the dropdown last posted, and what was
    chosen when it was created is not recorded anywhere to read back.

    So the deal itself is asked instead, and only where it answers plainly. A
    one-off: the marker row means a later deploy never second-guesses a type
    somebody has since set on purpose.
    """
    with app.app_context():
        try:
            marker = 'transaction_kind_from_evidence'
            if db.session.query(RefCounter).filter_by(
                    name=marker).one_or_none() is not None:
                return

            fixed = []
            for t in Transaction.query.all():
                project = getattr(t, 'project', None)
                if project is not None and project.decides_deal_kind:
                    continue          # its instruction already settles it
                told = _infer_transaction_kind(t)
                if told and transaction_kind(t.transaction_type) != told:
                    fixed.append((t.reference or t.id,
                                  t.transaction_type, told))
                    t.transaction_type = told
            db.session.add(RefCounter(name=marker, value=1))
            db.session.commit()
            if fixed:
                app.logger.info(
                    'Transactions retyped from what the deal says: %s',
                    '; '.join(f'{ref}: {was} -> {now}' for ref, was, now in fixed))
        except Exception:
            db.session.rollback()
            app.logger.exception(
                'Could not retype transactions from what the deal says')


def _migrate_enquiry_units():
    """Link enquiries already on file to the unit they are about.

    For every enquiry with no unit yet, its own text is read for the unit's
    reference (subject, notes, and the portal email itself), and failing that
    a building with only one live instruction gives the unit. Anything that is
    still a choice is left unlinked and shows as flagged for somebody to
    assign. An enquiry that already has a unit is never touched.

    A one-off, guarded by a marker row, so a later deploy never re-links an
    enquiry somebody has since deliberately changed.
    """
    with app.app_context():
        try:
            marker = 'enquiry_units_linked'
            if db.session.query(RefCounter).filter_by(
                    name=marker).one_or_none() is not None:
                return
            linked = 0
            for e in Enquiry.query.filter(Enquiry.project_id.is_(None)).all():
                bodies = [n.body for n in EnquiryNote.query.filter_by(
                    enquiry_id=e.id, direction='inbound').all() if n.body]
                proj, ref = resolve_unit_reference(
                    e.property_ref_received, e.subject, e.notes, *bodies)
                if proj is None and e.linked_property is not None:
                    proj = sole_unit_for(e.linked_property)
                if not e.property_ref_received:
                    received = ref
                    if not received and ' — ' in (e.subject or ''):
                        head, _, tail = e.subject.partition(' — ')
                        if head.startswith('Viewing request') or head in PORTAL_SOURCES:
                            received = tail
                    e.property_ref_received = (received or '')[:255] or None
                if proj is not None:
                    e.project_id = proj.id
                    if proj.property_id:
                        e.property_id = proj.property_id
                    linked += 1
            db.session.add(RefCounter(name=marker, value=1))
            db.session.commit()
            if linked:
                app.logger.info('Linked %s existing enquiries to their unit', linked)
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not link existing enquiries to their unit')


def _migrate_inherit_transaction_parties():
    """Link the owner on every deal whose instruction already names them.

    A transaction made before the link was inherited falls back to matching
    the typed name, and says so -- "matched to this record" rather than a
    party anybody chose. Where the instruction holds the answer that is not a
    guess, so the link is made once, here.

    Only the owner's side, only where nothing is linked already, and only
    where the instruction's client has an organisation to link. A one-off.
    """
    with app.app_context():
        try:
            marker = 'transaction_parties_inherited_v2'
            if db.session.query(RefCounter).filter_by(
                    name=marker).one_or_none() is not None:
                return
            linked = 0
            # Every deal, not only those on an instruction: the owner may be
            # linked to the property instead.
            for t in Transaction.query.all():
                if inherit_party_from_project(t) is not None:
                    linked += 1
            db.session.add(RefCounter(name=marker, value=1))
            db.session.commit()
            if linked:
                app.logger.info(
                    'Owners linked on %s transaction(s) from their instruction',
                    linked)
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not inherit the transaction parties')


def _migrate_transaction_kind_mismatches():
    """Put right every transaction whose type disagrees with its instruction.

    Records drifted for two reasons. The type dropdown on the record offered
    'Capital' and 'Leasehold', which stopped matching anything stored once the
    words became 'Letting' and 'Sale', so the browser fell back to the first
    option and every save silently retyped the deal as a sale. And where an
    instruction still carried a pre-list label such as "Letting", the record
    did not read it as deciding anything and fell back to the stored word.

    Both are fixed in the code. This corrects what they left behind. Only a
    transaction whose instruction actually settles the kind is touched -- one
    hanging off an appraisal or a prospect, or off no instruction at all, says
    what kind it is for itself and is left alone.
    """
    with app.app_context():
        try:
            fixed = 0
            for t in Transaction.query.filter(
                    Transaction.project_id.isnot(None)).all():
                if _apply_transaction_kind(t):
                    fixed += 1
            if fixed:
                db.session.commit()
                app.logger.info(
                    'Transactions retyped to match their instruction: %s', fixed)
        except Exception:
            db.session.rollback()
            app.logger.exception(
                'Could not reconcile transaction types with their instructions')


def _apply_transaction_kind(t):
    """Keep a transaction's stored type honest about its instruction.

    Where the instruction is To Let or For Sale it settles what kind of deal
    this is, so the stored word is set to match. Returns True if it changed
    anything, so a caller can say so.
    """
    project = getattr(t, 'project', None)
    if project is None or not project.decides_deal_kind:
        return False
    wanted = 'Sale' if project.is_sale else 'Letting'
    if transaction_kind(t.transaction_type) != wanted:
        t.transaction_type = wanted
        return True
    return False


def _migrate_transaction_kinds():
    """Rewrite Capital and Leasehold as Sale and Letting.

    They were the words for a tenure, not for a deal — a letting of a long
    leasehold is still a letting, and a transaction typed "Capital" told you
    nothing about whether anybody was buying.

    Only those two values are touched, and only to their exact counterpart.
    Anything else a record carries is left alone: an unfamiliar word is more
    likely to be something somebody meant than something to be corrected.
    """
    with app.app_context():
        changed = 0
        for old_word, new_word in LEGACY_KINDS.items():
            for t in Transaction.query.filter_by(transaction_type=old_word).all():
                t.transaction_type = new_word
                changed += 1
        if changed:
            db.session.commit()
            app.logger.info('Retyped %s transaction(s) as Letting or Sale', changed)


def _migrate_purge_email_enquiries():
    """Take every enquiry that was only ever an email out of the register.

    Two things are enquiries: a lead from the website and a lead from Zoopla.
    Everything else the mailbox filed there is correspondence -- a reply, a
    solicitor, a supplier, a landlord -- and it is kept in the mailbox, which
    is where it belongs.

    The sync no longer creates them. This removes the ones it left, and their
    notes with them. An enquiry from the website or Zoopla is never touched,
    whatever else is true of it, and neither is one somebody entered by hand
    with no email behind it.

    Deliberately not a one-off: anything the old behaviour left in a corner of
    the register goes on the next deploy rather than waiting to be noticed.
    The page at /admin/enquiry-cleanup lists exactly the same records.
    """
    with app.app_context():
        try:
            doomed = _enquiries_to_purge()
            if not doomed:
                return
            for enq in doomed:
                EnquiryNote.query.filter_by(enquiry_id=enq.id).delete(
                    synchronize_session=False)
                db.session.delete(enq)
            db.session.commit()
            app.logger.info(
                '%s enquiries that were only emails removed; website and '
                'Zoopla leads untouched', len(doomed))
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not clear the email enquiries')


def _migrate_retire_prospect():
    """Retire "Prospect" as a contact type, without losing anybody.

    A prospect is not what somebody is to a deal -- it is where a conversation
    has got to, which the Enquiries section records. Keeping it as a type left
    people filed as neither landlord nor tenant nor anything else useful.

    The label is cleared and the contact tagged "Review contact type" so they
    can be found and given the type they actually are. The contact, their
    enquiries, their organisation and every link are untouched: only the word
    goes. The record then shows the type as not set, which is honest -- the
    CRM does not know, and will not guess.
    """
    with app.app_context():
        try:
            marker = 'prospect_contact_type_retired'
            if db.session.query(RefCounter).filter_by(
                    name=marker).one_or_none() is not None:
                return
            cleared = 0
            for c in Contact.query.filter(Contact.contact_type == 'Prospect').all():
                c.contact_type = None
                if 'Review contact type' not in (contact_tags(c) or []):
                    set_contact_tags(c, contact_tags(c) + ['Review contact type'])
                cleared += 1
            db.session.add(RefCounter(name=marker, value=1))
            db.session.commit()
            if cleared:
                app.logger.info(
                    'Prospect retired as a contact type on %s contact(s); each '
                    'tagged "Review contact type"', cleared)
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not retire the Prospect contact type')


def _migrate_retire_client():
    """Retire "Client" as a classification, without losing anybody.

    "Client" said who we act for and invoice. It is not what somebody is to a
    deal, and it hid the difference between a landlord and a seller. The four
    types the CRM now uses answer that question, so this remaps what it safely
    can and leaves the rest alone.

    The rule is deliberately narrow. A contact filed as a Client is only
    remapped where their own instructions all point the same way: every one a
    letting makes them a Landlord, every one a sale makes them a Seller. A
    contact with both kinds, or with none, keeps their label and is tagged
    "Review contact type" so somebody can decide. Nothing is deleted, no
    relationship is broken, and no contact_type is invented from nothing.

    The same applies to organisation roles: a Client role on a project becomes
    Landlord or Seller only where the instruction says which. Vendor and
    Purchaser are renamed to Seller and Buyer outright, because those are the
    same thing under a different word.
    """
    with app.app_context():
        _add_columns('contacts', [('tags', 'TEXT'),
                                  ('req_status', 'TEXT'),
                                  ('req_use', 'TEXT')])
        renamed = remapped = flagged = 0

        # Vendor and Purchaser are the old words for Seller and Buyer. Nothing
        # to work out — the meaning is identical.
        for old_name, new_name in ORG_ROLE_LEGACY.items():
            for r in OrganisationRole.query.filter_by(role=old_name).all():
                r.role = new_name
                renamed += 1

        # A Client role on a project becomes whichever side of that deal they
        # were, where the instruction says. Where it does not, it is left.
        for r in OrganisationRole.query.filter_by(role='Client').all():
            project = Project.query.get(r.project_id) if r.project_id else None
            if project and project.instruction_type == INSTRUCTION_TO_LET:
                r.role, remapped = 'Landlord', remapped + 1
            elif project and project.instruction_type == INSTRUCTION_FOR_SALE:
                r.role, remapped = 'Seller', remapped + 1

        # Contacts filed as Client, judged only on their own instructions.
        for c in Contact.query.filter(Contact.contact_type == 'Client').all():
            kinds = set()
            for project in Project.query.filter_by(client_contact_id=c.id).all():
                if project.instruction_type == INSTRUCTION_TO_LET:
                    kinds.add('Landlord')
                elif project.instruction_type == INSTRUCTION_FOR_SALE:
                    kinds.add('Seller')
            for prop in Property.query.filter_by(client_contact_id=c.id).all():
                for project in Project.query.filter_by(property_id=prop.id).all():
                    if project.instruction_type == INSTRUCTION_TO_LET:
                        kinds.add('Landlord')
                    elif project.instruction_type == INSTRUCTION_FOR_SALE:
                        kinds.add('Seller')

            if len(kinds) == 1:
                kind = kinds.pop()
                c.contact_type = kind
                if not any(role.role == kind and role.is_current
                           for role in (c.roles or [])):
                    db.session.add(ContactRole(contact_id=c.id, role=kind,
                                               notes='From the retired Client type'))
                remapped += 1
            else:
                # Both kinds, or nothing to go on. Their record is untouched
                # and tagged, because guessing here would be worse than asking.
                if 'Review contact type' not in (contact_tags(c) or []):
                    set_contact_tags(c, contact_tags(c) + ['Review contact type'])
                flagged += 1

        if renamed or remapped or flagged:
            db.session.commit()
            app.logger.info(
                'Retired Client: %s role(s) renamed, %s remapped, %s flagged for review',
                renamed, remapped, flagged)


def _migrate_progression_columns():
    """When to chase a transaction next, and the completion being aimed at.

    TEXT and DATE only, both of which Postgres and SQLite read the same way.
    """
    with app.app_context():
        _add_columns('transactions', [
            ('next_call',         'DATE'),
            ('next_call_note',    'TEXT'),
            ('target_completion', 'DATE'),
        ])


def _migrate_rates_tables():
    """Business rates: the property's council and its confirmed figure.

    The three new tables come from db.create_all(). Only the columns added to
    the existing properties table need this. Booleans are given TRUE/FALSE
    rather than 1/0 — Postgres rejects an integer as a boolean default, and
    SQLite accepts it, so the wrong one passes every test and takes the live
    site down on deploy.
    """
    with app.app_context():
        _add_columns('properties', [
            ('council_id',             'INTEGER'),
            ('rates_confirmed',        'BOOLEAN DEFAULT FALSE'),
            ('rates_confirmed_amount', 'BIGINT'),
            ('rates_confirmed_on',     'DATE'),
            ('rates_confirmed_ref',    'TEXT'),
            ('rates_confirmed_by',     'TEXT'),
        ])
        try:
            seed_rates_reference()
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not seed the councils and multipliers')


def _migrate_project_references():
    """Put the project references in order once, then hand over to the counters.

    References used to be typed by hand: some projects had none, some used one
    format and some another, and nothing stopped two sharing a number. The
    first run files every project into the series its instruction type belongs
    to -- L for a letting, S for a sale, MA for a market appraisal, P for a
    prospect, A for archived -- numbers each series from 001 upward in the
    order the projects were created, records each high-water mark, and adds the
    unique index that keeps it that way.

    It is a one-off: the marker row means a later deploy never renumbers
    anything again. From then on this only fills a reference that is missing.
    """
    from sqlalchemy import text, inspect
    with app.app_context():
        try:
            insp = inspect(db.engine)
            if 'ref_counters' not in insp.get_table_names():
                db.create_all()

            marker = 'project_renumbered_cr_prefix'
            done = db.session.query(RefCounter).filter_by(
                name=marker).one_or_none()

            if done is None:
                # created_at is what every project has; id breaks any tie so
                # the order is total and identical on a re-run.
                projects = Project.query.order_by(
                    Project.created_at.is_(None),
                    Project.created_at.asc(),
                    Project.id.asc(),
                ).all()

                # Clear first: the column is unique, and moving L003 onto a row
                # while another still holds it would collide mid-loop.
                for proj in projects:
                    proj.project_ref = None
                db.session.flush()

                counts = {}
                for proj in projects:
                    series = project_ref_series(proj.instruction_type)
                    counts[series] = counts.get(series, 0) + 1
                    proj.project_ref = format_project_ref(series, counts[series])

                for series, total in counts.items():
                    row = db.session.query(RefCounter).filter_by(
                        name=f'project_{series}').one_or_none()
                    if row is None:
                        db.session.add(
                            RefCounter(name=f'project_{series}', value=total))
                    else:
                        row.value = max(row.value or 0, total)
                db.session.add(RefCounter(name=marker, value=1))
                db.session.commit()
                app.logger.info(
                    'Project references renumbered by series: %s',
                    ', '.join(f'{PROJECT_REF_SERIES[k]}={v}'
                              for k, v in sorted(counts.items())) or 'none')

            # Safety net, every boot: anything that reached the table without a
            # reference (a seeder, an import, a path added later) is given the
            # next number in its series. A fill, never a renumber -- references
            # already issued are not touched.
            blanks = Project.query.filter(
                db.or_(Project.project_ref.is_(None), Project.project_ref == '')
            ).order_by(Project.created_at.asc(), Project.id.asc()).all()
            if blanks:
                for proj in blanks:
                    proj.project_ref = allocate_project_ref(proj.instruction_type)
                db.session.commit()
                app.logger.info('Projects given a missing reference: %s',
                                len(blanks))

            # The real guarantee against two simultaneous creates colliding.
            # Added after the renumber, when the column is known to be clean.
            existing = {ix['name'] for ix in insp.get_indexes('projects')}
            if 'ix_projects_project_ref' not in existing:
                with db.engine.begin() as conn:
                    conn.execute(text(
                        'CREATE UNIQUE INDEX IF NOT EXISTS ix_projects_project_ref '
                        'ON projects (project_ref)'))
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not put the project references in order')


def _migrate_crm_columns():
    """Add CRM lifecycle-status + follow-up columns to contacts & organisations.
    Idempotent (only adds missing columns). contact_activities table is created
    by db.create_all(). Postgres backfills existing rows with the DEFAULT."""
    from sqlalchemy import text, inspect
    with app.app_context():
        insp = inspect(db.engine)
        cont_existing = {c['name'] for c in insp.get_columns('contacts')}
        org_existing  = {c['name'] for c in insp.get_columns('organisations')}
        cont_cols = [
            ('status',            "TEXT DEFAULT 'Prospect'"),
            ('preferred_move_in', 'DATE'),
            ('ms_contact_id', 'TEXT'), ('ms_synced_at', 'TIMESTAMP'),
            ('lease_length',      'TEXT'),
            ('assigned_agent',    'TEXT'),
            ('last_contact_date', 'DATE'),
            ('next_follow_up',    'DATE'),
        ]
        _add_columns('contacts', cont_cols)
        _add_columns('organisations', [('status', "TEXT DEFAULT 'Prospect'")])


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        # See serve.py: every table is brought up to its model before any
        # migration queries one.
        _sync_model_columns()
        _migrate_project_columns()
        _migrate_project_references()
        _migrate_listing_columns()
        _migrate_listings_table_columns()
        _migrate_document_columns()
        _migrate_enquiry_columns()
        _migrate_email_columns()
        _migrate_crm_columns()
        _migrate_rates_tables()
        _migrate_progression_columns()
        _migrate_contact_roles()
        _migrate_retire_client()
        _migrate_retire_prospect()
        _migrate_purge_email_enquiries()
        _migrate_transaction_kinds()
        _migrate_transaction_kind_mismatches()
        _migrate_transaction_kind_from_evidence()
        _migrate_inherit_transaction_parties()
        _migrate_sole_fee_earner()
        _migrate_invoice_number_floor()
        _migrate_transaction_references()
        _migrate_enquiry_units()
        _migrate_fold_unit_names()
        _ensure_default_user()
        if Property.query.count() == 0:
            import import_listings  # seeds the 32 website properties
            _seed_project_listings()
    app.run(debug=False, host='127.0.0.1', port=8080)

# GoHighLevel live sync (Cowan & Rutter sub-account)
import ghl_sync
ghl_sync.init(app, db, Contact=Contact, Enquiry=Enquiry, Project=Project)
