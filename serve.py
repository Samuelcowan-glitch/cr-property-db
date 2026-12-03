import os
from waitress import serve
from app import (app, db, _migrate_project_columns, _migrate_project_references, _migrate_listing_columns,
                 _migrate_listings_table_columns, _migrate_email_columns,
                 _migrate_enquiry_columns, _migrate_document_columns,
                 _migrate_crm_columns, _migrate_rates_tables, _migrate_progression_columns, _migrate_contact_roles, _migrate_retire_client, _migrate_retire_prospect, _migrate_purge_email_enquiries, _migrate_transaction_kinds, _migrate_transaction_kind_mismatches, _migrate_transaction_kind_from_evidence, _migrate_enquiry_units, _migrate_inherit_transaction_parties, _migrate_sole_fee_earner, _migrate_invoice_number_floor, _migrate_transaction_references, _migrate_fold_unit_names, _sync_model_columns, _migrate_security_columns, _migrate_diary_tables, _ensure_default_user, _seed_project_listings,
                 Property, Contact, Enquiry, EnquiryNote)

with app.app_context():
    db.create_all()
    # Before anything queries a model: bring every existing table up to its
    # model. A migration's SELECT names every column the model has, so a
    # column added by a later migration has to exist before an earlier one
    # runs. This is what stopped the deploys of 10-14 September.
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
    _migrate_security_columns()
    _migrate_diary_tables()
    _ensure_default_user()

    # First deploy only (empty DB): seed the 32 website properties, then give
    # each a Project + project-managed Listing so the public website is driven
    # by projects. Gated on an empty DB so it never recreates listings a user
    # later deletes, and never touches user-managed data on a persistent DB.
    if Property.query.count() == 0:
        try:
            import import_listings  # seeds the 32 website properties
            _seed_project_listings()
        except Exception as e:
            print(f"Seed warning: {e}")

# Poll the mailbox for portal leads (Zoopla etc.) and client emails. Silent
# no-op when the Microsoft 365 variables are not set.
try:
    from email_sync import start_background_sync
    start_background_sync(app, db, Contact, Enquiry, EnquiryNote)
except Exception as e:
    print(f'Email sync not started: {e}')

port = int(os.environ.get('PORT', 8080))
print("=" * 50)
print("  Cowan & Rutter Property Database v2")
print(f"  Open: http://localhost:{port}")
print("=" * 50)
serve(app, host='0.0.0.0', port=port, threads=4)
