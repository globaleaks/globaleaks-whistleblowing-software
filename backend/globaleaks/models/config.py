from sqlalchemy import and_, delete, or_, tuple_

from globaleaks import LANGUAGES_SUPPORTED_CODES
from globaleaks.models import Config, ConfigL10N
from globaleaks.models.config_desc import ConfigDescriptor, ConfigFilters, ConfigL10NFilters
from globaleaks.utils.onion import generate_onion_service_v3


root_tenant_keys = ["version", "version_db", "latest_version", "profile", "default_language", "subdomain", "hostname", "tor_onion_key", "onionservice", "https_accreditor", "https_admin", "https_analyst", "https_auditor", "https_cert", "https_custodian", "https_receiver", "https_transmitter", "wizard_done", "uuid", "name", "encryption", "https_whistleblower", "receipt_salt", "crypto_escrow_pub_key", "crypto_support_prv_key", "crypto_support_pub_key", "crypto_stat_pub_key", "counter_profiles", "counter_submissions", "counter_support_requests", "counter_tenants"]

secondary_tenant_keys = ["profile", "default_language", "subdomain", "hostname", "tor_onion_key", "onionservice", "https_accreditor", "https_admin", "https_analyst", "https_auditor", "https_cert", "https_custodian", "https_receiver", "https_transmitter", "wizard_done", "uuid", "name", "encryption", "https_whistleblower", "receipt_salt", "crypto_escrow_pub_key", "crypto_support_prv_key", "crypto_support_pub_key", "crypto_stat_pub_key", "counter_profiles", "counter_submissions", "counter_support_requests", "counter_tenants"]

protected_keys = ["version", "version_db", "latest_version", "profile", "default_language", "subdomain", "hostname", "tor_onion_key", "onionservice", "https_accreditor", "https_admin", "https_analyst", "https_auditor", "https_cert", "https_custodian", "https_receiver", "https_transmitter", "wizard_done", "uuid", "name", "encryption", "https_whistleblower", "receipt_salt", "crypto_escrow_pub_key", "crypto_support_prv_key", "crypto_support_pub_key", "crypto_stat_pub_key", "counter_profiles", "counter_submissions", "counter_support_requests", "counter_tenants"]


# The variables an administrator configures through a form: the ones the filters declare, and no
# other, so that what a site is said to hold never names the material it keeps for itself
configurable_keys = {k for keys in ConfigFilters.values() for k in keys} | \
                    {k for keys in ConfigL10NFilters.values() for k in keys}


# The languages of a site naming a profile are the ones the profile speaks, and no decision of the
# profile changes it: the profile writes the pages of the site, and a language it does not write
# would leave them empty. Left free they would promise what the platform does not do.
inherited_keys = ["languages_enabled", "languages_supported"]


# The variables the root tenant decides for the whole platform: they are read on the root tenant
# alone, and a value held by any other tenant is never read. A profile has nothing to decide of
# them, and no other tenant keeps them.
platform_keys = ["enable_developers_exception_notification", "tor_multiple_instances"]


# The variables a profile is allowed to leave to the sites naming it: every variable a form
# configures, less the keys by which a site is recognized or protected, the ones a site takes
# from its profile in any case and the ones the root tenant decides for everybody. A profile
# leaves free none of them until it says so, one by one: the ceiling says what it may decide,
# not what it has decided.
unlockable_keys = sorted(configurable_keys - set(protected_keys) - set(inherited_keys) - set(platform_keys))


DEFAULT_PROFILE_ID = 1000001


def db_get_tid_by_uuid(session, uuid):
    """
    Resolve the tenant ID of the site or of the profile designated by a UUID

    :param session: An ORM session
    :param uuid: The UUID of a site or of a profile
    :return: The tenant ID of the designated tenant or None
    """
    if not uuid:
        return None

    return session.query(Config.tid).filter(
        Config.var_name == 'uuid',
        Config.value == uuid
    ).scalar()


def db_get_pid_by_profile(session, profile_value):
    """
    Resolve the tenant ID of the profile referenced by the given profile value

    :param session: An ORM session
    :param profile_value: The value of the 'profile' configuration variable
    :return: The tenant ID of the referenced profile
    """
    if not profile_value:
        return None

    if profile_value == 'default':
        return DEFAULT_PROFILE_ID

    return db_get_tid_by_uuid(session, profile_value)


def db_get_pid(session, tid):
    profile_value = session.query(Config.value).filter(
        Config.tid == tid,
        Config.var_name == 'profile',
    ).scalar()

    return db_get_pid_by_profile(session, profile_value)


def db_get_signup_profile(session, tid):
    """
    Resolve the profile to be assigned to the tenants created via signup

    :param session: An ORM session
    :param tid: The tenant ID of the tenant handling the signups
    :return: The value of the 'profile' configuration variable to be used
    """
    profile_value = db_get_config_variable(session, tid, 'signup_profile')

    # Fall back on the default profile in case the configured profile
    # has been deleted in the meantime
    if not profile_value or db_get_pid_by_profile(session, profile_value) is None:
        profile_value = 'default'

    return profile_value


def db_get_signup_idp_config(session, tid):
    """
    Resolve the IdP configuration inherited by the tenants created via signup

    :param session: An ORM session
    :param tid: The tenant ID of the tenant handling the signups
    :return: The IdP configuration to be used for authenticating the signups
    """
    # The IdP of the profile is not disclosed nor used when the signup is
    # disabled and no registration is therefore possible
    if not db_get_config_variable(session, tid, 'enable_signup'):
        return {
            'signup_idp': False,
            'signup_idp_issuer': '',
            'signup_idp_client_id': ''
        }

    pid = db_get_pid_by_profile(session, db_get_signup_profile(session, tid))

    return {
        'signup_idp': db_get_profile_val(session, pid, 'idp'),
        'signup_idp_issuer': db_get_profile_val(session, pid, 'idp_issuer'),
        'signup_idp_client_id': db_get_profile_val(session, pid, 'idp_client_id')
    }


def db_get_profile_children(session, pid):
    """
    Retrieve the tenant IDs of the tenants inheriting from the given profile

    :param session: An ORM session
    :param pid: The tenant ID of the profile
    :return: The list of the tenant IDs referencing the profile
    """
    if pid == DEFAULT_PROFILE_ID:
        profile_value = 'default'
    else:
        profile_value = session.query(Config.value).filter(
            Config.tid == pid,
            Config.var_name == 'uuid'
        ).scalar()

    if not profile_value:
        return []

    return [tid for tid, in session.query(Config.tid).filter(
        Config.var_name == 'profile',
        Config.value == profile_value
    ).all()]


def db_get_writable_keys(session, tid, pid):
    """
    Resolve the variables an operator of the given tenant is allowed to write

    A profile is written by its own author, and so is a site naming no profile: both hold what
    they configure. A site naming a profile holds instead what the profile hands it, and writes
    only the variables the profile leaves customizable, among the ones the application allows a
    profile to decide of at all.

    The variables a site owns are writable in any case: a profile never hands them, so there is
    nothing of the profile to preserve in them, and among them are the ones by which a site is
    named and set up.

    :param session: An ORM session
    :param tid: The tenant ID of the tenant being written
    :param pid: The tenant ID of the profile the tenant names
    :return: The set of the writable variables, or None when every variable is writable
    """
    if tid >= DEFAULT_PROFILE_ID or pid is None or pid == DEFAULT_PROFILE_ID:
        return None

    customizable = session.query(Config.value).filter(Config.tid == pid,
                                                      Config.var_name == 'customizable_keys').scalar()

    if not isinstance(customizable, list):
        customizable = []

    return set(protected_keys) | (set(customizable) & set(unlockable_keys))


def db_get_customizable_keys(session, tid):
    """
    Resolve the variables the profile of a tenant leaves free to the sites naming it

    :param session: An ORM session
    :param tid: The tenant ID
    :return: The list of the variables left free
    """
    keys = ConfigFactory(session, tid).get_val('customizable_keys')

    return sorted(set(keys if isinstance(keys, list) else []) & set(unlockable_keys))


def db_get_held_keys(session, tid):
    """
    Resolve the variables a tenant holds a value of its own for

    A tenant owns the row of a variable only while its value departs from the one it would
    inherit: what it owns is therefore what it configured differently from its profile, or from
    the default of the application when it names none. Left out are the variables every tenant
    owns in any case, which tell one site from another rather than customize it, and the ones no
    form configures: the keys and the counters a site keeps for itself are not a configuration.

    :param session: An ORM session
    :param tid: The tenant ID
    :return: The sorted list of the variables the tenant holds
    """
    keys = {var_name for var_name, in session.query(Config.var_name)
                                             .filter(Config.tid == tid,
                                                     Config.var_name.notin_(protected_keys))}

    keys.update(var_name for var_name, in session.query(ConfigL10N.var_name)
                                                 .filter(ConfigL10N.tid == tid)
                                                 .distinct())

    return sorted(keys & configurable_keys)


def db_reset_key(session, tid, var_name):
    """
    Give up the value a tenant holds of its own for a variable

    Dropping the row of the tenant is the whole of it: from there on the variable resolves again
    on the inheritance chain, and follows what the profile hands from then on.

    :param session: An ORM session
    :param tid: The tenant ID
    :param var_name: The name of the variable
    """
    session.query(Config).filter(Config.tid == tid,
                                 Config.var_name == var_name).delete(synchronize_session=False)

    session.query(ConfigL10N).filter(ConfigL10N.tid == tid,
                                     ConfigL10N.var_name == var_name).delete(synchronize_session=False)


def db_get_profile_val(session, pid, var_name):
    """
    Resolve a configuration variable on the inheritance chain of a profile

    :param session: An ORM session
    :param pid: The tenant ID of the profile
    :param var_name: The name of the configuration variable
    :return: The value configured on the profile, on the default profile or the descriptor default
    """
    for lookup_tid in [pid, DEFAULT_PROFILE_ID]:
        if lookup_tid is None:
            continue

        value = session.query(Config.value).filter(
            Config.tid == lookup_tid,
            Config.var_name == var_name
        ).scalar()

        if value is not None:
            return value

    return get_default(ConfigDescriptor[var_name].default)


def get_default(default):
    if callable(default):
        return default()

    return default


def process_items(combined_values, tid, pid):
    # Step 1: Split by tid
    by_tid = {DEFAULT_PROFILE_ID: {}, pid: {}, tid: {}}

    for item in combined_values:
        if item.tid in by_tid:
            by_tid[item.tid][item.var_name] = item

    # Step 2: Merge in priority order: default < profile < tenant
    result = {**by_tid[DEFAULT_PROFILE_ID], **by_tid[pid], **by_tid[tid]}

    return result, by_tid[tid], by_tid[pid], by_tid[DEFAULT_PROFILE_ID]


def db_get_configs(session, filter_name):
    configs = {}

    for tid, var_name, value in session.query(Config.tid, Config.var_name, Config.value) \
                                       .filter(Config.var_name.in_(ConfigFilters[filter_name])):
        configs.setdefault(tid, {})[var_name] = value

    return configs


class ConfigFactory:
    def __init__(self, session, tid):
        self.session = session
        self.tid = tid
        self.pid = db_get_pid(session, tid)

    def get_all(self, filter_name):
        filters = [
          Config.tid.in_([self.tid, self.pid, DEFAULT_PROFILE_ID]),
          Config.var_name.in_(ConfigFilters[filter_name])
        ]

        combined_values = self.session.query(Config).filter(*filters).all()
        return process_items(combined_values, self.tid, self.pid)

    def get_cfg(self, var_name):
        configurations = self.session.query(Config).filter(Config.var_name == var_name).filter(
            Config.tid.in_([self.tid, self.pid, DEFAULT_PROFILE_ID])
        ).all()

        return {config.tid: config for config in configurations}

    def get_val(self, var_name):
        config = self.get_cfg(var_name)
        if not config:
            return get_default(ConfigDescriptor[var_name].default)

        if self.tid in config:
            return config.get(self.tid).value
        elif self.pid in config:
            return config.get(self.pid).value
        else:
            return config.get(DEFAULT_PROFILE_ID).value

    def set_val(self, var_name, value):
        # A protected key belongs to the site alone and is read on its own row:
        # it is never dropped in favour of the value the profile holds
        config = {} if var_name in protected_keys else self.get_cfg(var_name)

        # The value the site would inherit: from its profile, or from the default profile
        inherited = config.get(self.pid) if self.pid in config else config.get(DEFAULT_PROFILE_ID)
        if inherited is not None and inherited.value == value:
            if self.tid in config:
                self.session.delete(config[self.tid])

            return

        self.session.merge(Config({'tid': self.tid, 'var_name': var_name, 'value': value}))

    def remove_val(self, tid, var_name):
        self.session.query(Config).filter(Config.tid == tid, Config.var_name == var_name).delete(synchronize_session=False)

    def sync_profile(self, t_result, d_result):
        tid_list = db_get_profile_children(self.session, self.tid)

        for entry in self.session.query(Config).filter(Config.tid.in_(tid_list)).all():
            if entry.var_name not in protected_keys and entry.var_name in t_result and t_result[entry.var_name] == entry.value or entry.var_name not in t_result and entry.var_name in d_result and d_result[entry.var_name].value == entry.value:
                self.remove_val(entry.tid, entry.var_name)

    @staticmethod
    def inherited_value(k, p_result, d_result):
        """
        Return the value a site inherits for a variable: from its profile, or from the default
        profile

        :return: Whether a value is inherited, and the value
        """
        if k in p_result:
            return True, p_result[k].value

        if k in d_result:
            return True, d_result[k].value

        return False, None

    def update_inherited_var(self, k, v, value, t_result, p_result, d_result):
        """
        Only the default profile owns every variable; the other tenants resolve the missing ones
        from their profile: the row of the site is dropped when its value returns to the inherited
        one, and written when it departs from it
        """
        # An emptied field returns to the inherited value; False and 0 are held against the
        # profile
        reset = value is None or value in ('', [])

        inherited, inherited_value = self.inherited_value(k, p_result, d_result)

        # A protected key belongs to the site alone: equal to the default it is written all the same
        matches = k not in protected_keys and inherited and value == inherited_value

        if k not in t_result:
            if not reset and not matches:
                self.session.add(Config({'tid': self.tid, 'var_name': k, 'value': value}))

            return

        if not reset and not matches:
            v.set_v(value)
            t_result[k] = value
            return

        if k not in protected_keys:
            self.remove_val(self.tid, k)
            del t_result[k]

    def update(self, filter_name, data):
        # A site naming a profile writes only what the profile unlocks: the rest of the request is
        # dropped here rather than on the form, so that the profile holds whatever the client sends
        writable = db_get_writable_keys(self.session, self.tid, self.pid)

        result, t_result, p_result, d_result = self.get_all(filter_name)
        for k, v in result.items():
            if k not in data or (writable is not None and k not in writable):
                continue

            if self.tid == DEFAULT_PROFILE_ID:
                t_result[k] = data[k]
                v.set_v(data[k])
                continue

            self.update_inherited_var(k, v, data[k], t_result, p_result, d_result)

        # The default profile has children too: the sites that name no other profile
        if self.tid >= DEFAULT_PROFILE_ID:
            self.sync_profile(t_result, d_result)

    def serialize(self, filter_name):
        values, _, _, _ = self.get_all(filter_name)
        return {k: v.value for k, v in values.items()}


class ConfigL10NFactory:
    def __init__(self, session, tid):
        self.session = session
        self.tid = tid
        self.pid = db_get_pid(session, tid)

    def get_all(self, filter_name, lang):
        filters = [
          ConfigL10N.tid.in_([self.tid, self.pid, DEFAULT_PROFILE_ID]),
          ConfigL10N.lang == lang,
          ConfigL10N.var_name.in_(ConfigL10NFilters[filter_name])
        ]

        combined_values = self.session.query(ConfigL10N).filter(*filters).all()
        result, t_result, p_result, d_result = process_items(combined_values, self.tid, self.pid)
        return list(result.values()), t_result, p_result, d_result

    def get_cfg(self, lang, var_name):
        configurations = self.session.query(ConfigL10N).filter(ConfigL10N.lang == lang, ConfigL10N.var_name == var_name).filter(
            ConfigL10N.tid.in_([self.tid, self.pid, DEFAULT_PROFILE_ID])
        ).all()

        return {config.tid: config for config in configurations}

    def get_val(self, lang, var_name):
        config = self.get_cfg(lang, var_name)
        if not config:
            return ""

        if self.tid in config:
            return config.get(self.tid).value
        elif self.pid in config:
            return config.get(self.pid).value
        else:
            return config.get(DEFAULT_PROFILE_ID).value

    def inherits_value(self, config, value):
        """
        Tell whether the text the tenant inherits is already the given one

        The text is inherited from the profile of the tenant, or from the default
        profile when the profile of the tenant does not override it.

        :param config: The entries of the variable, keyed by the tenant they belong to
        :param value: The text being set
        """
        if self.pid in config:
            return config[self.pid].value == value

        return DEFAULT_PROFILE_ID in config and config[DEFAULT_PROFILE_ID].value == value

    def set_val(self, lang, var_name, value):
        config = self.get_cfg(lang, var_name)

        # A text equal to the inherited one is not stored as an override of the
        # tenant, and an override that became equal to it is dropped
        if config and self.inherits_value(config, value):
            if self.tid in config:
                self.session.delete(config[self.tid])

            return

        self.session.merge(ConfigL10N({'tid': self.tid, 'lang': lang, 'var_name': var_name, 'value': value}))

    def remove_val(self, tid, lang, var_name):
        self.session.query(ConfigL10N).filter(ConfigL10N.tid == tid, ConfigL10N.lang == lang, ConfigL10N.var_name == var_name).delete(synchronize_session=False)

    def reset(self, filter_name):
        # Dropping the overrides of the tenant restores the inheritance of the
        # texts from the profile of the tenant
        self.session.query(ConfigL10N) \
                    .filter(ConfigL10N.tid == self.tid,
                            ConfigL10N.var_name.in_(ConfigL10NFilters[filter_name])) \
                    .delete(synchronize_session=False)

    def sync_profile(self, lang, t_result, d_result):
        tid_list = db_get_profile_children(self.session, self.tid)

        for entry in self.session.query(ConfigL10N).filter(ConfigL10N.tid.in_(tid_list)).all():
            if (entry.var_name not in protected_keys and entry.var_name in t_result and t_result[entry.var_name] == entry.value) or (entry.var_name not in t_result and entry.var_name in d_result and d_result[entry.var_name] == entry.value):
                self.remove_val(entry.tid, lang, entry.var_name)

    def update_own_value(self, k, data, lang, c_map, t_result):
        """
        Store the text of the tenant that inherits none, adding the entry when it is missing

        :param k: The name of the variable
        :param data: The texts being set, keyed by variable
        :param lang: The language of the texts
        :param c_map: The entries in force for the tenant, keyed by variable
        :param t_result: The texts the tenant overrides, keyed by variable
        """
        if k in c_map:
            c_map[k].set_v(data[k])
            t_result[k] = data[k]
        else:
            self.session.add(ConfigL10N({'tid': self.tid, 'lang': lang, 'var_name': k, 'value': data[k]}))

    def update_inheriting_value(self, k, data, lang, c_map, results):
        """
        Store the text of a tenant that inherits from a profile

        An empty text, or one equal to the inherited one, drops the override of
        the tenant instead of storing it, so that the tenant keeps inheriting.

        :param k: The name of the variable
        :param data: The texts being set, keyed by variable
        :param lang: The language of the texts
        :param c_map: The entries in force for the tenant, keyed by variable
        :param results: The texts the tenant overrides, the ones of its profile
                        and the ones of the default profile, keyed by variable
        """
        t_result, p_result, d_result = results

        # A text nobody writes is inherited as the empty text: a variable the profile leaves
        # empty has no row of its own anywhere, and a site that saves the form without touching
        # it must not start holding one
        if k in p_result:
            inherited = p_result[k].value
        elif k in d_result:
            inherited = d_result[k].value
        else:
            inherited = ''

        if k in t_result:
            if not data[k] or data[k] == inherited:
                self.remove_val(self.tid, lang, k)
                del t_result[k]
            else:
                c_map[k].set_v(data[k])
                t_result[k] = data[k]
        elif data[k] and data[k] != inherited:
            self.session.add(ConfigL10N({'tid': self.tid, 'lang': lang, 'var_name': k, 'value': data[k]}))

    def update(self, filter_name, data, lang):
        # The texts of a site naming a profile are held by the profile, but for the ones it unlocks
        writable = db_get_writable_keys(self.session, self.tid, self.pid)

        result, t_result, p_result, d_result = self.get_all(filter_name, lang)
        c_map = {c.var_name: c for c in result}

        for k in (x for x in ConfigL10NFilters[filter_name]
                  if x in data and (writable is None or x in writable)):
            # Who inherits nothing writes what it is given; everyone else is compared with what
            # it inherits, and holds a row only while it departs from it. Having no row of one's
            # own is the normal state of an inheriting tenant, not a reason to be given one.
            if self.tid == DEFAULT_PROFILE_ID:
                self.update_own_value(k, data, lang, c_map, t_result)
            else:
                self.update_inheriting_value(k, data, lang, c_map, (t_result, p_result, d_result))

        # The default profile has children too: the sites that name no other profile
        if self.tid >= DEFAULT_PROFILE_ID:
            self.sync_profile(lang, t_result, d_result)

    def serialize(self, filter_name, lang):
        rows, _, _, _ = self.get_all(filter_name, lang)

        ret = {var_name: "" for var_name in ConfigL10NFilters[filter_name]}

        for c in rows:
            if c.var_name in ConfigL10NFilters[filter_name]:
                ret[c.var_name] = c.value

        return ret


def db_get_config_variable(session, tid, var):
    return ConfigFactory(session, tid).get_val(var)


def db_set_config_variable(session, tid, var, val):
    ConfigFactory(session, tid).set_val(var, val)


def db_get_own_config_variable(session, tid, var_name):
    """
    Read a configuration variable of a tenant without inheriting it

    :param session: An ORM session
    :param tid: The tenant ID
    :param var_name: The configuration variable
    :return: The value configured on the tenant or the default of the variable
    """
    config = session.query(Config) \
                    .filter(Config.tid == tid,
                            Config.var_name == var_name) \
                    .one_or_none()

    if config is None:
        return get_default(ConfigDescriptor[var_name].default)

    return config.value

def db_get_protected_users(session, tid):
    """
    Return the list of ids of the users protected from deletion and password reset.
    """
    value = ConfigFactory(session, tid).get_val('protected_users')

    return value if isinstance(value, list) else []


def db_set_own_config_variable(session, tid, var_name, value):
    """
    Write a configuration variable on the tenant itself

    :param session: An ORM session
    :param tid: The tenant ID
    :param var_name: The configuration variable
    :param value: The value to be stored
    """
    session.merge(Config({'tid': tid, 'var_name': var_name, 'value': value}))


def initialize_config(session, tid, data):
    variables = {}

    # Initialization valid for any tenant
    for name, desc in ConfigDescriptor.items():
        variables[name] = get_default(desc.default)

    pid = None

    if tid != 1:
        # Initialization valid for secondary tenants
        variables['profile'] = data['profile']
        pid = db_get_pid_by_profile(session, data['profile'])

    # The onion service is generated only where the profile enables it; the others are subdomains of
    # the root one
    if db_get_profile_val(session, pid, 'onionservice_enable'):
        variables['onionservice'], variables['tor_onion_key'] = generate_onion_service_v3()

    if tid == 1:
        for name in root_tenant_keys:
            session.add(Config({'tid': tid, 'var_name': name, 'value': variables[name]}))

    elif tid < 1000001:
        for name in secondary_tenant_keys:
            session.add(Config({'tid': tid, 'var_name': name, 'value': variables[name]}))

    elif tid == DEFAULT_PROFILE_ID:
        for name, value in variables.items():
            session.add(Config({'tid': tid, 'var_name': name, 'value': value}))


def _load_default_texts(session, appdata):
    """
    Load on the default profile the texts of the node and of the notification templates, in every
    language supported; a template the translation has not reached holds its source language,
    served instead of an empty text
    """
    for lang in LANGUAGES_SUPPORTED_CODES:
        for d in ['node', 'notification']:
            data = appdata['templates'] if d == 'notification' else appdata[d]

            for k in ConfigL10NFilters[d]:
                value = data.get(k, {}).get(lang) or data.get(k, {}).get('en', '')
                if value:
                    session.add(ConfigL10N({'tid': DEFAULT_PROFILE_ID, 'lang': lang, 'var_name': k, 'value': value}))


def _held_values(session, tid):
    """
    Return the variables a tenant holds and their values, the protected ones excluded

    :param session: An ORM session
    :param tid: The tenant ID
    """
    return session.query(Config.var_name, Config.value) \
                  .filter(Config.tid == tid, Config.var_name.notin_(protected_keys))


# The variables whose rows are never deleted while their tenant exists (see globaleaks.orm): the
# users a tenant protects are changed by gl-admin alone
UNDELETABLE_KEYS = ['protected_users']


def _drop_inherited_values(session):
    """
    Drop from the tenants the values they hold equal to the ones they inherit, or empty

    A tenant that does not hold a variable reads it from the profile it names, or from the default
    profile: a value equal to the one it would read that way is a copy of it, and is dropped so
    that the tenant follows what it inherits. The comparison is made against the profile of the
    tenant and not against the default profile alone: a value equal to the default of the
    application is an override on a tenant whose profile holds a different one, and is kept.
    """
    session.execute(delete(Config)
                    .where(and_(Config.tid != DEFAULT_PROFILE_ID, Config.value == '',
                                Config.var_name.notin_(UNDELETABLE_KEYS)))
                    .execution_options(synchronize_session=False))

    profiles = {tid: uuid for tid, uuid in session.query(Config.tid, Config.value)
                                                  .filter(Config.var_name == 'uuid',
                                                          Config.tid > DEFAULT_PROFILE_ID)}

    # The tenants naming no profile, or naming the default one, inherit from the default profile,
    # and so do the profiles themselves
    inheriting_from_default = and_(
        Config.tid != DEFAULT_PROFILE_ID,
        Config.tid.notin_(session.query(Config.tid)
                                 .filter(Config.var_name == 'profile',
                                         Config.value.in_(list(profiles.values()))))
    )

    session.execute(delete(Config)
                    .where(and_(inheriting_from_default,
                                Config.var_name.notin_(UNDELETABLE_KEYS),
                                tuple_(Config.var_name, Config.value).in_(_held_values(session, DEFAULT_PROFILE_ID))))
                    .execution_options(synchronize_session=False))

    for pid, uuid in profiles.items():
        members = Config.tid.in_(session.query(Config.tid)
                                        .filter(Config.var_name == 'profile', Config.value == uuid))

        held_by_profile = session.query(Config.var_name).filter(Config.tid == pid)

        session.execute(delete(Config)
                        .where(and_(members,
                                    Config.var_name.notin_(UNDELETABLE_KEYS),
                                    or_(tuple_(Config.var_name, Config.value).in_(_held_values(session, pid)),
                                        and_(Config.var_name.notin_(held_by_profile),
                                             tuple_(Config.var_name, Config.value).in_(_held_values(session, DEFAULT_PROFILE_ID))))))
                        .execution_options(synchronize_session=False))


def load_defaults(session, appdata):
    # The variables no longer defined by the application are dropped at every
    # update, so that the migrations do not need to retire them
    session.query(Config).filter(Config.var_name.notin_(list(ConfigDescriptor.keys()))).delete(synchronize_session=False)

    l10n_keys = list({key for keys in ConfigL10NFilters.values() for key in keys})
    session.query(ConfigL10N).filter(ConfigL10N.var_name.notin_(l10n_keys)).delete(synchronize_session=False)

    # What the root tenant decides for the platform is read on it alone: a value another tenant
    # holds is never read, and would only show as a customization nobody made
    session.query(Config).filter(Config.tid != 1,
                                 Config.var_name.in_(platform_keys)).delete(synchronize_session=False)

    session.query(Config).filter(Config.tid == DEFAULT_PROFILE_ID,
                                 Config.var_name.notin_(UNDELETABLE_KEYS)).delete(synchronize_session=False)
    session.query(ConfigL10N).filter(ConfigL10N.tid == DEFAULT_PROFILE_ID).delete(synchronize_session=False)

    kept = {x[0] for x in session.query(Config.var_name).filter(Config.tid == DEFAULT_PROFILE_ID)}

    for key in ConfigDescriptor:
        if key in kept:
            continue

        session.add(Config({'tid': DEFAULT_PROFILE_ID, 'var_name': key, 'value': get_default(ConfigDescriptor[key].default)}))

    _load_default_texts(session, appdata)

    session.flush()

    _drop_inherited_values(session)

    subquery = session.query(
        ConfigL10N.var_name,
        ConfigL10N.lang,
        ConfigL10N.value
    ).filter(ConfigL10N.tid == DEFAULT_PROFILE_ID)

    stmt = delete(ConfigL10N).where(
        and_(
            ConfigL10N.tid != DEFAULT_PROFILE_ID,
            or_(
                tuple_(ConfigL10N.var_name, ConfigL10N.lang, ConfigL10N.value).in_(subquery),
                ConfigL10N.value == ''
            )
        )
    )

    session.execute(stmt.execution_options(synchronize_session=False))
