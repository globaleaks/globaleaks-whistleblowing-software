import {ChangeDetectorRef, Component, OnInit, inject} from "@angular/core";
import {AppConfigService} from "@app/services/root/app-config.service";
import {Constants} from "@app/shared/constants/constants";
import {PreferenceResolver} from "@app/shared/resolvers/preference.resolver";
import {UtilsService} from "@app/shared/services/utils.service";
import {AuthenticationService} from "@app/services/helper/authentication.service";
import {AppDataService} from "@app/app-data.service";
import {NgbModal, NgbModalRef} from "@ng-bootstrap/ng-bootstrap";
import {Enable2faComponent} from "@app/shared/modals/enable2fa/enable2fa.component";
import {TwoFactorAuthData} from "@app/services/helper/2fa.data.service";
import {HttpService} from "@app/shared/services/http.service";
import {
  EncryptionRecoveryKeyComponent
} from "@app/shared/modals/encryption-recovery-key/encryption-recovery-key.component";
import {TranslateService, TranslatePipe} from "@ngx-translate/core";
import {ConfirmationWith2faComponent} from "@app/shared/modals/confirmation-with2fa/confirmation-with2fa.component";
import {
  ConfirmationWithPasswordComponent
} from "@app/shared/modals/confirmation-with-password/confirmation-with-password.component";
import {FormsModule} from "@angular/forms";
import {NgSelectComponent} from "@ng-select/ng-select";

type InlineField = "name" | "public_name" | "mail_address";

@Component({
    selector: "src-preference-tab1",
    templateUrl: "./preference-tab1.component.html",
    standalone: true,
    imports: [FormsModule, NgSelectComponent, TranslatePipe]
})
export class PreferenceTab1Component implements OnInit {
  private readonly cdr = inject(ChangeDetectorRef);
  protected appConfigService = inject(AppConfigService);
  private readonly translateService = inject(TranslateService);
  private readonly httpService = inject(HttpService);
  private readonly twoFactorAuthData = inject(TwoFactorAuthData);
  private readonly modalService = inject(NgbModal);
  appDataService = inject(AppDataService);
  protected preferenceResolver = inject(PreferenceResolver);
  private readonly utilsService = inject(UtilsService);
  protected authenticationService = inject(AuthenticationService);


  protected readonly Constants = Constants;

  editing: Record<InlineField, boolean> = {name: false, public_name: false, mail_address: false};
  draft: Record<InlineField, string> = {name: "", public_name: "", mail_address: ""};
  languageModel = "";
  role = "";
  userRole: string;
  roleOptions: { value: string, role: string }[] = [];

  constructor() {
    this.languageModel = this.preferenceResolver.dataModel.language;
  }

  ngOnInit(): void {
    this.role = this.utilsService.rolel10n(this.authenticationService.session?.role ?? "");
    this.role = this.role ? this.translateService.instant(this.role) : '';
    setTimeout(() => {
      this.languageModel = this.preferenceResolver.dataModel.language;
      this.cdr.markForCheck();
    }, 150);
    const roles = this.preferenceResolver.dataModel.profile.roles || [];
    this.roleOptions = roles.map(role => ({value: role, role: role === 'receiver' ? 'Recipient' : (role.charAt(0).toUpperCase() + role.slice(1))}));
    this.userRole = this.preferenceResolver.dataModel.role;
  }

  startEditing(field: InlineField) {
    this.draft[field] = this.preferenceResolver.dataModel[field];
    this.editing[field] = true;
  }

  cancelEditing(field: InlineField) {
    this.editing[field] = false;
  }

  saveField(field: InlineField) {
    const request = {...this.preferenceResolver.dataModel, [field]: this.draft[field]};
    this.httpService.updatePreferenceResource(JSON.stringify(request)).subscribe(
      {
        next: (user) => {
          const dataModel = this.preferenceResolver.dataModel;
          dataModel.name = user.name;
          dataModel.public_name = user.public_name;
          dataModel.mail_address = user.mail_address;
          dataModel.change_email_address = user.change_email_address;
          this.editing[field] = false;
        }
      }
    );
  }

  toggle2FA(event: Event) {
    if (!this.preferenceResolver.dataModel.two_factor) {
      const array = new Uint32Array(32);

      window.crypto.getRandomValues(array);

      this.twoFactorAuthData.totp.secret = "";
      this.twoFactorAuthData.totp.qrcode_string = "";

      this.modalService.open(Enable2faComponent, {backdrop: 'static', keyboard: false, ariaLabelledBy: 'modal-title'});

    } else {
      const modalRef = this.modalService.open(ConfirmationWith2faComponent, {backdrop: 'static', keyboard: false, ariaLabelledBy: 'modal-title'});
      modalRef.componentInstance.confirmFunction = (secret: string) => {
        if (secret) {
          const data = {
            "operation": "disable_2fa",
            "args": {}
          };

          this.httpService.requestOperationsRecovery(data, this.utilsService.encodeString(secret)).subscribe(
            {
              next: () => {
                this.preferenceResolver.dataModel.two_factor = !this.preferenceResolver.dataModel.two_factor;
                this.utilsService.reloadCurrentRoute();
              },
              error: () => {
               this.toggle2FA(event);
              }
            }
          );
        }
      };
    }

    event.preventDefault();
    return false;
  }

  onDefaultRoleChange(role: string) {
    this.preferenceResolver.dataModel.role = role;
    this.preferenceResolver.dataModel.profile.role = role;
  }

  showEncryptionRecoveryKey(text: string) {
    this.preferenceResolver.dataModel.clicked_recovery_key = true;
    const modalRef = this.modalService.open(EncryptionRecoveryKeyComponent, {
      backdrop: 'static',
      keyboard: false,
      ariaLabelledBy: 'modal-title'
    });
    modalRef.componentInstance.erk = text.match(/.{1,4}/g)!.join("-");
  }

  getEncryptionRecoveryKeyTrigger(result: any, event: Event) {
    const data = {
      "operation": "get_recovery_key",
      "args": {}
    };

    this.httpService.requestOperationsRecovery(data, this.utilsService.encodeString(result)).subscribe(
      {
        next: response => {
          this.showEncryptionRecoveryKey(response.data["text"]);
        },
        error: (error: any) => {
          if (error.error["error_message"] === "Authentication Failed" || error.error["error_message"] === "Two Factor authentication required") {
            this.getEncryptionRecoveryKey(event);
          } else {
            this.showEncryptionRecoveryKey(error.error["text"]);
          }
        }
      }
    );
  }

  getEncryptionRecoveryKey(event: Event) {
    let modalRef: NgbModalRef;
      if (this.preferenceResolver.dataModel.two_factor) {
      modalRef = this.modalService.open(ConfirmationWith2faComponent, {backdrop: 'static', keyboard: false, ariaLabelledBy: 'modal-title'});
    } else {
      modalRef = this.modalService.open(ConfirmationWithPasswordComponent, {backdrop: 'static', keyboard: false, ariaLabelledBy: 'modal-title'});
    }

    modalRef.componentInstance.confirmFunction = (secret: string) => {
      this.getEncryptionRecoveryKeyTrigger(secret, event);
    };
  }

  save() {
    this.httpService.updatePreferenceResource(JSON.stringify(this.preferenceResolver.dataModel)).subscribe();
  };

  onlanguagechange() {
    this.preferenceResolver.dataModel.language = this.languageModel;
  }

}
