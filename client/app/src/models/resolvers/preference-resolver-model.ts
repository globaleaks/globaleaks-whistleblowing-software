export class preferenceResolverModel {
  id: string;
  creation_date: string;
  username: string;
  salt: string;
  orm: string;
  role: string;
  enabled: boolean;
  require_two_factor = false;
  last_login: string;
  name: string;
  description: string;
  public_name: string;
  mail_address: string;
  change_email_address: string;
  language: string;
  password_change_needed: boolean;
  password_change_date: string;
  picture: boolean;
  tid: number;
  notification: boolean;
  encryption: boolean;
  escrow: boolean;
  two_factor = false;
  forcefully_selected: boolean;
  can_postpone_expiration: boolean;
  can_delete_submission: boolean;
  can_grant_access_to_reports: boolean;
  can_edit_general_settings: boolean;
  can_transfer_access_to_reports: boolean;
  clicked_recovery_key: boolean;
  accepted_privacy_policy: string;
  contexts: string[];
  permissions: { can_upload_files: boolean }
  can_redact_information: boolean;
  can_mask_information: boolean;
}
