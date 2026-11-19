# The keys of a site its accounts hand one another
from globaleaks.handlers.support import db_reconcile_support_key
from globaleaks.handlers.user import db_check_statistical_key, db_reconcile_statistical_key


def db_share_site_keys(session, tid, user, cc):
    """
    Let an account holding its private key give the keys of the site it reaches to the accounts
    still missing them: called when the keys of an account are born, at its login and when its
    password changes, with the account that holds them (the creator, for a new account)

    :param session: An ORM session
    :param tid: A tenant ID
    :param user: The account holding the private key
    :param cc: The private key of the account
    """
    # Imported here: the handlers of the custodians reach back to the users through the administration
    from globaleaks.handlers.custodian import db_get_custodians, db_share_identity_access_requests  # noqa: PLC0415

    db_reconcile_statistical_key(session, tid, user, cc)
    db_reconcile_support_key(session, tid, user, cc)

    # A custodian gives the other custodians the identity access requests they miss, as those
    # created or holding no key when the requests were made
    if user.role == 'custodian':
        db_share_identity_access_requests(session, tid, user.id, cc, db_get_custodians(session, tid).all())


def db_check_site_keys(session, tid):
    """
    Take the keys of the site away from the accounts whose role no longer entitles them; called
    whenever the roles of the accounts change or an account goes away

    :param session: An ORM session
    :param tid: A tenant ID
    """
    db_check_statistical_key(session, tid)
