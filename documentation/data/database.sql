CREATE TABLE archivedschema (
	hash TEXT(64) NOT NULL, 
	schema TEXT NOT NULL, 
	PRIMARY KEY (hash)
);
CREATE TABLE auditlog (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	tid INTEGER, 
	date DATETIME NOT NULL, 
	type TEXT(24) NOT NULL, 
	user_id TEXT(36), 
	object_id TEXT(36), 
	data TEXT, 
	crypto_key TEXT(3) NOT NULL
);
CREATE TABLE exchange (
	id TEXT(36) NOT NULL, 
	type INTEGER NOT NULL, 
	source TEXT(36) NOT NULL, 
	target TEXT(36) NOT NULL, 
	channel TEXT(36) NOT NULL, 
	questionnaire TEXT(36) NOT NULL, 
	request_questionnaire TEXT(36) NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE tenant (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	creation_date DATETIME NOT NULL, 
	active BOOLEAN NOT NULL
);
CREATE TABLE user_profile (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	name TEXT NOT NULL, 
	role INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE supportrequest (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	progressive INTEGER NOT NULL, 
	creation_date DATETIME NOT NULL, 
	update_date DATETIME NOT NULL, 
	author_id TEXT(36), 
	crypto_pub_key TEXT NOT NULL, 
	crypto_prv_key TEXT NOT NULL, 
	root_crypto_prv_key TEXT NOT NULL, 
	crypto_author_prv_key TEXT NOT NULL, 
	mail_address TEXT NOT NULL, 
	status INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	UNIQUE (tid, progressive), 
	CHECK (status IN (0, 1, 2))
);
CREATE INDEX ix_supportrequest_status ON supportrequest (status);
CREATE INDEX ix_supportrequest_tid ON supportrequest (tid);
CREATE INDEX ix_supportrequest_author_id ON supportrequest (author_id);
CREATE TABLE config (
	tid INTEGER NOT NULL, 
	var_name TEXT(64) NOT NULL, 
	value TEXT NOT NULL, 
	update_date DATETIME NOT NULL, 
	PRIMARY KEY (tid, var_name), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE customtexts (
	tid INTEGER NOT NULL, 
	lang TEXT(12) NOT NULL, 
	texts TEXT NOT NULL, 
	PRIMARY KEY (tid, lang), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE enabledlanguage (
	tid INTEGER NOT NULL, 
	name TEXT(12) NOT NULL, 
	PRIMARY KEY (tid, name), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE file (
	tid INTEGER, 
	id TEXT(36) NOT NULL, 
	name TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	UNIQUE (tid, name)
);
CREATE TABLE mail (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	creation_date DATETIME NOT NULL, 
	address TEXT NOT NULL, 
	subject TEXT NOT NULL, 
	body TEXT NOT NULL, 
	secondary_smtp BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE questionnaire (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	name TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE redirect (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	path1 TEXT NOT NULL, 
	path2 TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE subscriber (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	subdomain TEXT NOT NULL, 
	language TEXT(12) NOT NULL, 
	user_id TEXT NOT NULL, 
	name TEXT NOT NULL, 
	surname TEXT NOT NULL, 
	phone TEXT NOT NULL, 
	email TEXT NOT NULL, 
	tax_code TEXT, 
	organization_name TEXT NOT NULL, 
	organization_tax_code TEXT, 
	organization_vat_code TEXT, 
	organization_location TEXT NOT NULL, 
	activation_token TEXT, 
	client_ip_address TEXT NOT NULL, 
	client_user_agent TEXT NOT NULL, 
	registration_date DATETIME NOT NULL, 
	tos1 TEXT NOT NULL, 
	tos2 TEXT NOT NULL, 
	creation_date DATETIME NOT NULL, 
	state INTEGER, 
	organization_email TEXT, 
	organization_institutional_site TEXT NOT NULL, 
	accreditation_date DATETIME, 
	recipient_user_id TEXT NOT NULL, 
	recipient_name TEXT, 
	recipient_surname TEXT, 
	recipient_email TEXT, 
	recipient_tax_code TEXT, 
	requestor_id TEXT, 
	PRIMARY KEY (id, tid), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	UNIQUE (subdomain), 
	UNIQUE (organization_tax_code), 
	UNIQUE (organization_vat_code), 
	UNIQUE (activation_token)
);
CREATE TABLE submissionstatus (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	label TEXT NOT NULL, 
	"order" INTEGER NOT NULL, 
	tip_timetolive INTEGER NOT NULL, 
	PRIMARY KEY (id, tid), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE statisticalreporttemplate (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	label TEXT NOT NULL, 
	creation_date DATETIME NOT NULL, 
	data TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE user_profile_role (
	profile_id TEXT(36) NOT NULL, 
	role INTEGER NOT NULL, 
	PRIMARY KEY (profile_id, role), 
	FOREIGN KEY(profile_id) REFERENCES user_profile (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	UNIQUE (profile_id, role), 
	CHECK (role IN (0, 1, 2, 3, 4, 5))
);
CREATE TABLE user_profile_permission (
	profile_id TEXT(36) NOT NULL, 
	permission TEXT NOT NULL, 
	PRIMARY KEY (profile_id, permission), 
	FOREIGN KEY(profile_id) REFERENCES user_profile (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	UNIQUE (profile_id, permission), 
	CHECK (permission IN ('can_manage_settings', 'can_manage_users', 'can_manage_user_profiles', 'can_manage_channels', 'can_manage_questionnaires', 'can_manage_case_management', 'can_manage_notifications', 'can_manage_network', 'can_manage_sites', 'can_manage_auditlog', 'can_manage_support', 'can_delete_submission', 'can_postpone_expiration', 'can_grant_access_to_reports', 'can_redact_information', 'can_mask_information', 'can_transfer_access_to_reports', 'can_reopen_reports', 'can_send_communications', 'can_configure_statistical_report_templates'))
);
CREATE TABLE supportmessage (
	id TEXT(36) NOT NULL, 
	support_request_id TEXT(36) NOT NULL, 
	creation_date DATETIME NOT NULL, 
	author_id TEXT(36), 
	content TEXT NOT NULL, 
	new BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(support_request_id) REFERENCES supportrequest (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_supportmessage_author_id ON supportmessage (author_id);
CREATE INDEX ix_supportmessage_support_request_id ON supportmessage (support_request_id);
CREATE TABLE config_l10n (
	tid INTEGER NOT NULL, 
	lang TEXT(12) NOT NULL, 
	var_name TEXT(64) NOT NULL, 
	value TEXT NOT NULL, 
	update_date DATETIME NOT NULL, 
	PRIMARY KEY (tid, lang, var_name), 
	FOREIGN KEY(tid, lang) REFERENCES enabledlanguage (tid, name) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE context (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	show_steps_navigation_interface BOOLEAN NOT NULL, 
	allow_recipients_selection BOOLEAN NOT NULL, 
	maximum_selectable_receivers INTEGER NOT NULL, 
	select_all_receivers BOOLEAN NOT NULL, 
	tip_timetolive INTEGER NOT NULL, 
	tip_reminder INTEGER NOT NULL, 
	name TEXT NOT NULL, 
	description TEXT NOT NULL, 
	show_receivers_in_alphabetical_order BOOLEAN NOT NULL, 
	score_threshold_high INTEGER NOT NULL, 
	score_threshold_medium INTEGER NOT NULL, 
	questionnaire_id TEXT(36) NOT NULL, 
	additional_questionnaire_id TEXT(36) NOT NULL, 
	slug TEXT(100) NOT NULL, 
	hidden BOOLEAN NOT NULL, 
	"order" INTEGER NOT NULL, 
	internally_available BOOLEAN NOT NULL, 
	provide_access_code BOOLEAN NOT NULL, 
	template_id TEXT(36) NOT NULL, 
	exchange BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(questionnaire_id) REFERENCES questionnaire (id) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_context_questionnaire_id ON context (questionnaire_id);
CREATE INDEX ix_context_additional_questionnaire_id ON context (additional_questionnaire_id);
CREATE TABLE submissionsubstatus (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	submissionstatus_id TEXT(36) NOT NULL, 
	label TEXT NOT NULL, 
	"order" INTEGER NOT NULL, 
	tip_timetolive INTEGER NOT NULL, 
	PRIMARY KEY (id, tid), 
	FOREIGN KEY(tid, submissionstatus_id) REFERENCES submissionstatus (tid, id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE step (
	id TEXT(36) NOT NULL, 
	questionnaire_id TEXT(36) NOT NULL, 
	label TEXT NOT NULL, 
	description TEXT NOT NULL, 
	triggered_by_score INTEGER NOT NULL, 
	"order" INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(questionnaire_id) REFERENCES questionnaire (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_step_questionnaire_id ON step (questionnaire_id);
CREATE TABLE statisticalreport (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	label TEXT NOT NULL, 
	creation_date DATETIME NOT NULL, 
	template_id TEXT(36), 
	data TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(template_id) REFERENCES statisticalreporttemplate (id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_statisticalreport_template_id ON statisticalreport (template_id);
CREATE TABLE context_additional_questionnaire (
	context_id TEXT(36) NOT NULL, 
	questionnaire_id TEXT(36) NOT NULL, 
	PRIMARY KEY (context_id, questionnaire_id), 
	FOREIGN KEY(context_id) REFERENCES context (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(questionnaire_id) REFERENCES questionnaire (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	UNIQUE (context_id, questionnaire_id)
);
CREATE TABLE user_profile_context (
	profile_id TEXT(36) NOT NULL, 
	context_id TEXT(36) NOT NULL, 
	PRIMARY KEY (profile_id, context_id), 
	FOREIGN KEY(profile_id) REFERENCES user_profile (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(context_id) REFERENCES context (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	UNIQUE (profile_id, context_id)
);
CREATE TABLE field (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	x INTEGER NOT NULL, 
	y INTEGER NOT NULL, 
	width INTEGER NOT NULL, 
	label TEXT NOT NULL, 
	description TEXT NOT NULL, 
	hint TEXT NOT NULL, 
	placeholder TEXT NOT NULL, 
	required BOOLEAN NOT NULL, 
	multi_entry BOOLEAN NOT NULL, 
	triggered_by_score INTEGER NOT NULL, 
	step_id TEXT(36), 
	fieldgroup_id TEXT(36), 
	type TEXT NOT NULL, 
	instance INTEGER NOT NULL, 
	template_id TEXT(36), 
	template_override_id TEXT(36), 
	statistical BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(step_id) REFERENCES step (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(fieldgroup_id) REFERENCES field (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(template_id) REFERENCES field (id) DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(template_override_id) REFERENCES field (id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED, 
	CHECK (instance IN (0, 1, 2))
);
CREATE INDEX ix_field_fieldgroup_id ON field (fieldgroup_id);
CREATE INDEX ix_field_template_id ON field (template_id);
CREATE INDEX ix_field_template_override_id ON field (template_override_id);
CREATE INDEX ix_field_step_id ON field (step_id);
CREATE TABLE internaltip (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	creation_date DATETIME NOT NULL, 
	update_date DATETIME NOT NULL, 
	context_id TEXT(36) NOT NULL, 
	additional_questionnaire_id TEXT(36) NOT NULL, 
	type TEXT(24) NOT NULL, 
	allow_transmission BOOLEAN NOT NULL, 
	operator_id TEXT(33) NOT NULL, 
	progressive INTEGER NOT NULL, 
	access_count INTEGER NOT NULL, 
	tor BOOLEAN NOT NULL, 
	mobile BOOLEAN NOT NULL, 
	score INTEGER NOT NULL, 
	expiration_date DATETIME NOT NULL, 
	reminder_date DATETIME NOT NULL, 
	enable_whistleblower_identity BOOLEAN NOT NULL, 
	important BOOLEAN NOT NULL, 
	label TEXT NOT NULL, 
	last_access DATETIME NOT NULL, 
	status TEXT(36), 
	substatus TEXT(36), 
	receipt_change_needed BOOLEAN NOT NULL, 
	receipt_hash TEXT(64) NOT NULL, 
	crypto_prv_key TEXT(84) NOT NULL, 
	crypto_pub_key TEXT(56) NOT NULL, 
	crypto_tip_pub_key TEXT(56) NOT NULL, 
	crypto_tip_prv_key TEXT(84) NOT NULL, 
	crypto_escrow_bkp1_key TEXT(84) NOT NULL, 
	crypto_escrow_bkp2_key TEXT(84) NOT NULL, 
	crypto_stat_tip_prv_key TEXT(84) NOT NULL, 
	deprecated_crypto_files_pub_key TEXT(56) NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (tid, progressive), 
	UNIQUE (tid, receipt_hash), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(context_id) REFERENCES context (id) DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE user (
	id TEXT(36) NOT NULL, 
	tid INTEGER NOT NULL, 
	creation_date DATETIME NOT NULL, 
	username TEXT NOT NULL, 
	salt TEXT(24) NOT NULL, 
	hash TEXT(64) NOT NULL, 
	name TEXT NOT NULL, 
	description TEXT NOT NULL, 
	public_name TEXT NOT NULL, 
	role INTEGER NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	last_login DATETIME NOT NULL, 
	mail_address TEXT NOT NULL, 
	language TEXT(12) NOT NULL, 
	password_change_needed BOOLEAN NOT NULL, 
	password_change_date DATETIME NOT NULL, 
	crypto_prv_key TEXT(84) NOT NULL, 
	crypto_pub_key TEXT(56) NOT NULL, 
	crypto_rec_key TEXT(80) NOT NULL, 
	crypto_bkp_key TEXT(84) NOT NULL, 
	crypto_global_stat_prv_key TEXT(84), 
	crypto_log_prv_key TEXT(84) NOT NULL, 
	crypto_escrow_prv_key TEXT(84) NOT NULL, 
	crypto_escrow_bkp1_key TEXT(84) NOT NULL, 
	crypto_escrow_bkp2_key TEXT(84) NOT NULL, 
	change_email_address TEXT NOT NULL, 
	change_email_token TEXT, 
	change_email_date DATETIME NOT NULL, 
	notification BOOLEAN NOT NULL, 
	forcefully_selected BOOLEAN NOT NULL, 
	readonly BOOLEAN NOT NULL, 
	two_factor_secret TEXT(32) NOT NULL, 
	reminder_date DATETIME NOT NULL, 
	profile_id TEXT(36) NOT NULL, 
	status INTEGER NOT NULL, 
	idp_id TEXT NOT NULL, 
	crypto_support_prv_key TEXT NOT NULL, 
	pgp_key_fingerprint TEXT NOT NULL, 
	pgp_key_public TEXT NOT NULL, 
	pgp_key_expiration DATETIME NOT NULL, 
	last_expiration_reminder_date DATETIME NOT NULL, 
	accepted_privacy_policy DATETIME NOT NULL, 
	clicked_recovery_key BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tid) REFERENCES tenant (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(profile_id) REFERENCES user_profile (id) DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(profile_id, role) REFERENCES user_profile_role (profile_id, role) DEFERRABLE INITIALLY DEFERRED, 
	CHECK (role IN (0, 1, 2, 3, 4, 5)), 
	UNIQUE (change_email_token)
);
CREATE TABLE internaltip_transmission (
	internaltip_id TEXT(36) NOT NULL, 
	transmitting_internaltip_id TEXT(36) NOT NULL, 
	PRIMARY KEY (internaltip_id, transmitting_internaltip_id), 
	FOREIGN KEY(internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(transmitting_internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE comment (
	id TEXT(36) NOT NULL, 
	creation_date DATETIME NOT NULL, 
	internaltip_id TEXT(36) NOT NULL, 
	author_id TEXT(36), 
	content TEXT NOT NULL, 
	visibility INTEGER NOT NULL, 
	new BOOLEAN NOT NULL, 
	hash_sha256 TEXT(64), 
	hash_sha512 TEXT(128), 
	state INTEGER NOT NULL, 
	verification_date DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_comment_internaltip_id ON comment (internaltip_id);
CREATE TABLE fieldattr (
	field_id TEXT(36) NOT NULL, 
	name TEXT NOT NULL, 
	type INTEGER NOT NULL, 
	value TEXT NOT NULL, 
	PRIMARY KEY (field_id, name), 
	UNIQUE (field_id, name), 
	FOREIGN KEY(field_id) REFERENCES field (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	CHECK (type IN (0, 1, 2, 3))
);
CREATE TABLE fieldoption (
	id TEXT(36) NOT NULL, 
	field_id TEXT(36) NOT NULL, 
	"order" INTEGER NOT NULL, 
	label TEXT NOT NULL, 
	hint1 TEXT NOT NULL, 
	hint2 TEXT NOT NULL, 
	score_points INTEGER NOT NULL, 
	score_type INTEGER NOT NULL, 
	block_submission BOOLEAN NOT NULL, 
	trigger_receiver TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(field_id) REFERENCES field (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_fieldoption_field_id ON fieldoption (field_id);
CREATE TABLE identityaccessrequest (
	id TEXT(36) NOT NULL, 
	internaltip_id TEXT(36) NOT NULL, 
	request_date DATETIME NOT NULL, 
	request_user_id TEXT(36) NOT NULL, 
	request_motivation TEXT, 
	reply_date DATETIME NOT NULL, 
	reply_user_id TEXT(36), 
	reply_motivation TEXT NOT NULL, 
	reply TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_identityaccessrequest_internaltip_id ON identityaccessrequest (internaltip_id);
CREATE TABLE internalfile (
	id TEXT(36) NOT NULL, 
	creation_date DATETIME NOT NULL, 
	internaltip_id TEXT(36) NOT NULL, 
	name TEXT NOT NULL, 
	content_type TEXT NOT NULL, 
	size TEXT NOT NULL, 
	new BOOLEAN NOT NULL, 
	reference_id TEXT(36) NOT NULL, 
	hash_sha256 TEXT(64), 
	hash_sha512 TEXT(128), 
	state INTEGER NOT NULL, 
	verification_date DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_internalfile_internaltip_id ON internalfile (internaltip_id);
CREATE TABLE internaltipanswers (
	internaltip_id TEXT(36) NOT NULL, 
	questionnaire_hash TEXT(64) NOT NULL, 
	questionnaire_id TEXT(36) NOT NULL, 
	creation_date DATETIME NOT NULL, 
	answers TEXT NOT NULL, 
	hash_sha256 TEXT(64), 
	hash_sha512 TEXT(128), 
	PRIMARY KEY (internaltip_id, questionnaire_hash), 
	FOREIGN KEY(internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE internaltipdata (
	internaltip_id TEXT(36) NOT NULL, 
	"key" TEXT NOT NULL, 
	creation_date DATETIME NOT NULL, 
	value TEXT NOT NULL, 
	hash_sha256 TEXT(64), 
	hash_sha512 TEXT(128), 
	PRIMARY KEY (internaltip_id, "key"), 
	UNIQUE (internaltip_id, "key"), 
	FOREIGN KEY(internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE receiver_context (
	context_id TEXT(36) NOT NULL, 
	receiver_id TEXT(36) NOT NULL, 
	"order" INTEGER NOT NULL, 
	PRIMARY KEY (context_id, receiver_id), 
	FOREIGN KEY(context_id) REFERENCES context (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(receiver_id) REFERENCES user (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE receiverfile (
	id TEXT(36) NOT NULL, 
	internaltip_id TEXT(36) NOT NULL, 
	author_id TEXT(36), 
	name TEXT NOT NULL, 
	size INTEGER NOT NULL, 
	content_type TEXT NOT NULL, 
	creation_date DATETIME NOT NULL, 
	access_date DATETIME NOT NULL, 
	description TEXT NOT NULL, 
	visibility INTEGER NOT NULL, 
	new BOOLEAN NOT NULL, 
	hash_sha256 TEXT(64), 
	hash_sha512 TEXT(128), 
	state INTEGER NOT NULL, 
	verification_date DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	CHECK (visibility IN (0, 1, 2))
);
CREATE INDEX ix_receiverfile_internaltip_id ON receiverfile (internaltip_id);
CREATE TABLE receivertip (
	id TEXT(36) NOT NULL, 
	internaltip_id TEXT(36) NOT NULL, 
	receiver_id TEXT(36) NOT NULL, 
	access_date DATETIME NOT NULL, 
	last_access DATETIME NOT NULL, 
	last_notification DATETIME NOT NULL, 
	new BOOLEAN NOT NULL, 
	enable_notifications BOOLEAN NOT NULL, 
	crypto_tip_prv_key TEXT(84) NOT NULL, 
	deprecated_crypto_files_prv_key TEXT(84) NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (internaltip_id, receiver_id), 
	FOREIGN KEY(internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(receiver_id) REFERENCES user (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_receivertip_internaltip_id ON receivertip (internaltip_id);
CREATE INDEX ix_receivertip_receiver_id ON receivertip (receiver_id);
CREATE TABLE redaction (
	id TEXT(36) NOT NULL, 
	reference_id TEXT(36) NOT NULL, 
	entry TEXT NOT NULL, 
	internaltip_id TEXT(36) NOT NULL, 
	temporary_redaction TEXT NOT NULL, 
	permanent_redaction TEXT NOT NULL, 
	update_date DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(internaltip_id) REFERENCES internaltip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_redaction_internaltip_id ON redaction (internaltip_id);
CREATE TABLE fieldoptiontriggerfield (
	option_id TEXT(36) NOT NULL, 
	object_id TEXT(36) NOT NULL, 
	sufficient BOOLEAN NOT NULL, 
	PRIMARY KEY (option_id, object_id), 
	FOREIGN KEY(option_id) REFERENCES fieldoption (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(object_id) REFERENCES field (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE fieldoptiontriggerstep (
	option_id TEXT(36) NOT NULL, 
	object_id TEXT(36) NOT NULL, 
	sufficient BOOLEAN NOT NULL, 
	PRIMARY KEY (option_id, object_id), 
	FOREIGN KEY(option_id) REFERENCES fieldoption (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(object_id) REFERENCES step (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE identityaccessrequest_custodian (
	identityaccessrequest_id TEXT(36) NOT NULL, 
	custodian_id TEXT(36) NOT NULL, 
	crypto_tip_prv_key TEXT(84) NOT NULL, 
	PRIMARY KEY (identityaccessrequest_id, custodian_id), 
	FOREIGN KEY(identityaccessrequest_id) REFERENCES identityaccessrequest (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(custodian_id) REFERENCES user (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE whistleblowerfile (
	id TEXT(36) NOT NULL, 
	internalfile_id TEXT(36) NOT NULL, 
	receivertip_id TEXT(36) NOT NULL, 
	access_date DATETIME NOT NULL, 
	new BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(internalfile_id) REFERENCES internalfile (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, 
	FOREIGN KEY(receivertip_id) REFERENCES receivertip (id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX ix_whistleblowerfile_internalfile_id ON whistleblowerfile (internalfile_id);
CREATE INDEX ix_whistleblowerfile_receivertip_id ON whistleblowerfile (receivertip_id);
